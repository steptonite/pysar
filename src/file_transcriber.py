"""Offline file transcription: ffmpeg decode → chunk → whisper → Markdown.

Powers the "transcribe a file" screen in Settings. A video/audio file is
decoded to 16 kHz mono PCM on disk (never in RAM — a 2 h video is ~230 MB and
the target machine has 8 GB), cut into ~60 s chunks at quiet points so words
aren't split mid-syllable, and each chunk goes through the same whisper client
as live dictation. Output is a Markdown transcript with media timecodes.

No AppKit imports — the module is unit-testable like transcripts.py. Callbacks
are invoked from the worker thread; marshalling to the main thread is the
caller's job.
"""

import array
import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import threading
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

from .transcriber import transcribe_meeting
from .transcripts import SegmentSidecar, transcripts_dir

SAMPLE_RATE = 16000  # whisper.cpp expects 16 kHz mono s16le
CHUNK_SEC = 60  # seconds fed per whisper call
TAIL_SEARCH_SEC = 5  # window at a chunk's end searched for a quiet split point
SILENCE_PEAK = 24  # exact/near digital silence only; quiet speech must survive
SILENCE_RMS = 8.0


# ── ffmpeg discovery ─────────────────────────────────────────────────────────


def _find_binary(name: str) -> str | None:
    path = shutil.which(name)
    if path:
        return path
    # The .app bundle's PATH doesn't include Homebrew, so check its prefixes.
    for candidate in (f"/opt/homebrew/bin/{name}", f"/usr/local/bin/{name}"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def ffmpeg_path() -> str | None:
    return _find_binary("ffmpeg")


def ffprobe_path() -> str | None:
    return _find_binary("ffprobe")


# ── Pure helpers (testable) ──────────────────────────────────────────────────


def probe(path: str) -> tuple[float | None, str | None]:
    """Returns (duration_seconds, error). Exactly one of them is always None."""
    ffprobe = ffprobe_path()
    if ffprobe is None:
        return None, "ffmpeg not installed"
    try:
        completed = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_type",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None, "ffprobe timed out"
    except Exception as exc:
        return None, f"ffprobe failed: {exc}"

    output = completed.stdout
    if "codec_type=audio" not in output:
        return None, "no audio track"
    duration: float | None = None
    for line in output.splitlines():
        if line.startswith("duration="):
            with contextlib.suppress(ValueError):
                duration = float(line.split("=", 1)[1])
    if duration is None or duration <= 0:
        return None, "could not parse duration"
    return duration, None


def split_plan(total_sec: float, chunk_sec: float = CHUNK_SEC) -> list[tuple[float, float]]:
    """Gapless (start, end) windows covering [0, total]. A final remainder
    shorter than 10 s is merged into the previous window — whisper tends to
    hallucinate on tiny tails."""
    if total_sec <= chunk_sec:
        return [(0.0, total_sec)]
    chunks: list[tuple[float, float]] = []
    pos = 0.0
    while pos < total_sec:
        end = min(pos + chunk_sec, total_sec)
        chunks.append((pos, end))
        pos = end
    if len(chunks) >= 2 and (chunks[-1][1] - chunks[-1][0]) < 10.0:
        last = chunks.pop()
        prev = chunks.pop()
        chunks.append((prev[0], last[1]))
    return chunks


def pcm_to_wav(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw s16le mono PCM in a minimal WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def find_quiet_split(
    pcm: bytes, sample_rate: int = SAMPLE_RATE, tail_sec: float = TAIL_SEARCH_SEC
) -> int:
    """Byte offset (sample-aligned) of the quietest 200 ms window inside the
    last ``tail_sec`` seconds — the least-bad place to cut so a word isn't
    split across two whisper calls. Chunks shorter than 2×tail are kept whole.

    Uses a prefix sum over |sample| so the scan is O(n), not O(n·window)."""
    samples = array.array("h")
    samples.frombytes(pcm)
    total = len(samples)
    window = int(sample_rate * 0.2)
    if window == 0 or total < int(tail_sec * sample_rate) * 2:
        return len(pcm)

    search_start = max(0, total - int(tail_sec * sample_rate))
    if search_start > total - window:
        return len(pcm)

    tail = samples[search_start:]
    prefix = [0]
    acc = 0
    for v in tail:
        acc += v if v >= 0 else -v
        prefix.append(acc)

    best_local = 0
    best_energy = None
    for start in range(len(tail) - window + 1):
        energy = prefix[start + window] - prefix[start]
        if best_energy is None or energy < best_energy:
            best_energy = energy
            best_local = start
    return (search_start + best_local) * 2


def is_clearly_silent(pcm: bytes) -> bool:
    """Conservative pre-Whisper gate for digital silence.

    This intentionally does not try to recognize speech.  It only rejects a
    near-zero signal; ambiguous room tone and quiet speech are preserved and
    left to the server's Silero VAD.
    """
    if not pcm:
        return True
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    if samples.size == 0:
        return True
    peak = float(np.max(np.abs(samples)))
    rms = float(np.sqrt(np.mean(samples * samples)))
    return peak <= SILENCE_PEAK and rms <= SILENCE_RMS


# ── The job ──────────────────────────────────────────────────────────────────


class FileTranscriptionJob:
    """Transcribes one media file on a daemon thread.

    Callbacks fire on the worker thread. Progress is 0.0–1.0 of decoded audio
    consumed. cancel() stops after the in-flight whisper call; the partial
    transcript is kept and on_done still fires (a half transcript is useful)."""

    def __init__(
        self,
        path: str,
        mode: str,
        on_progress: Callable[[float], None],
        on_done: Callable[[str], None],
        on_error: Callable[[str], None],
        prompt: str = "",
        on_paused: Callable[[], None] | None = None,
        diarize: bool = False,
        on_phase: Callable[[str], None] | None = None,
        speakers: int = 0,
    ) -> None:
        self._path = path
        self._mode = mode
        self._prompt = prompt
        self._diarize = diarize
        self._speakers = int(speakers or 0)
        # Скільки шкали віддано тексту: решта — прохід по голосах, щоб
        # «100%» стояло на КІНЦІ роботи, а не на кінці розшифровки.
        self._text_share = 0.85 if diarize else 1.0
        self._diar_ticks = 0
        self._on_progress = on_progress
        self._on_done = on_done
        self._on_error = on_error
        self._on_paused = on_paused or (lambda: None)
        # Чим саме зайнятий файл ЗАРАЗ: "" (розшифровка) чи "diarize". Шкала у
        # відсотках нічого не каже людині про другу фазу, а вона довга: 06.09.2026
        # автор побачив «готово» тоді, коли по температурі маку робота ще йшла.
        self._on_phase = on_phase or (lambda _ph: None)
        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._running = False
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._cancel_event.set()
        self._pause_event.set()

    def pause(self) -> None:
        self._pause_event.clear()

    def resume(self) -> None:
        self._pause_event.set()

    def _cool_down(self, phase_when_done: str = "") -> bool:
        """Пауза між шматками, поки мак не охолоне. True — можна працювати далі.

        🔴 Саме пауза, а не зупинка: транскрибація файлу йде годинами, і вбитий
        через перегрів прогін — це втрачена година. Місце вибране не випадково:
        тут щойно закінчився шматок і ще не почався наступний, тож затримка не
        ріже ані звук, ані текст. Ідея автора 11.09.2026."""
        from . import thermal

        gate = thermal.gate()
        if not gate.enabled_for("files"):
            return True

        def state(holding: bool, temp: float | None) -> None:
            with contextlib.suppress(Exception):
                if holding and temp is not None:
                    self._on_phase(f"cool:{round(temp)}")
                else:
                    self._on_phase(phase_when_done)

        return gate.wait(should_stop=self._cancel_event.is_set, on_state=state, scope="files")

    def _diarize_result(self, md_path: Path, sidecar: Path, raw_path: str | None) -> None:
        """Другий файл поруч: той самий текст, розкладений по голосах.

        Тут же — межа відповідальності: збій розділення НЕ має права зіпсувати
        транскрипт, який уже готовий і вже на диску, тож усе загорнуто."""
        if not raw_path or not Path(sidecar).exists():
            return

        def tick(_msg: str = "") -> None:
            # Рух у хвості шкали = чесний сигнал «ще працюю». Точний відсоток
            # тут не рахується (рушій його не дає), але шкала не бреше «готово».
            self._diar_ticks += 1
            frac = self._text_share + (1.0 - self._text_share) * min(self._diar_ticks / 12.0, 0.95)
            with contextlib.suppress(Exception):
                self._on_progress(frac)

        with contextlib.suppress(Exception):
            self._on_phase("diarize")
        try:
            from . import diarize as _diar

            if not _diar.is_ready():
                ok, msg = _diar.ensure_ready()
                if not ok:
                    print(f"⚠️ diarization unavailable: {msg}")
                    return
            # Розділення гріє мак СИЛЬНІШЕ за саму розшифровку: whisper рахує
            # на відеоядрі, а цей рушій — на процесорі (помітив автор
            # 11.09.2026), тож тут ворота потрібні навіть більше.
            out = _diar.label_transcript(
                Path(sidecar),
                {None: Path(raw_path)},
                progress=tick,
                speakers=self._speakers,
                gate=lambda: self._cool_down("diarize"),
            )
            print(f"🗣 speakers split → {out}")
        except Exception as e:
            print(f"⚠️ diarization failed for {md_path.name}: {e}")
        finally:
            with contextlib.suppress(Exception):
                self._on_phase("")

    def _run(self) -> None:
        raw_path: str | None = None
        md_path: Path | None = None
        try:
            _duration, err = probe(self._path)
            if err is not None:
                self._on_error(err)
                return

            ffmpeg = ffmpeg_path()
            if ffmpeg is None:
                self._on_error("ffmpeg not installed")
                return

            with tempfile.NamedTemporaryFile(delete=False, suffix=".raw") as tmp:
                raw_path = tmp.name
            # -y: the temp file already exists; without it ffmpeg blocks on an
            # interactive overwrite prompt forever.
            result = subprocess.run(
                [
                    ffmpeg,
                    "-v",
                    "error",
                    "-y",
                    "-i",
                    self._path,
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    str(SAMPLE_RATE),
                    "-f",
                    "s16le",
                    raw_path,
                ],
                capture_output=True,
                text=True,
                timeout=7200,
            )
            if result.returncode != 0:
                tail = result.stderr[-300:] if result.stderr else "unknown ffmpeg error"
                self._on_error(f"ffmpeg decode failed: {tail}")
                return

            # Progress runs off the ACTUAL decoded size — ffprobe's duration is
            # an estimate and trusting it can over- or under-run the loop.
            total_bytes = os.path.getsize(raw_path)
            if total_bytes == 0:
                self._on_error("decoded audio is empty")
                return

            src = Path(self._path)
            now = datetime.now()
            md_path = transcripts_dir() / (
                f"file_{src.stem}_{now.strftime('%Y-%m-%d_%H-%M-%S')}.md"
            )
            bytes_per_chunk = CHUNK_SEC * SAMPLE_RATE * 2
            consumed = 0
            carry = b""

            # Той самий сайдкар меж часу, що й у записі зустрічей (06.09.2026):
            # без нього готовий транскрипт нема як покласти на аудіо, а отже нема
            # як розділити спікерів, не перерозшифровуючи файл.
            with (
                SegmentSidecar(md_path, {"source_file": src.name, "mode": self._mode}) as side,
                open(md_path, "w", encoding="utf-8") as md,
            ):
                md.write(
                    f"# Pysar — {src.name}\n\n"
                    f"_transcribed {now.strftime('%Y-%m-%d %H:%M')}, "
                    f"language: {self._mode}_\n\n"
                )
                md.flush()

                with open(raw_path, "rb") as raw:
                    while True:
                        if self._cancel_event.is_set():
                            md.write("_— cancelled —_\n")
                            md.flush()
                            self._on_done(str(md_path))
                            return

                        # pause() takes effect at a safe chunk boundary. cancel()
                        # releases this wait, so a paused job remains cancellable.
                        if not self._pause_event.is_set():
                            self._on_paused()
                            self._pause_event.wait()
                        if self._cancel_event.is_set():
                            continue

                        # Тепло — така сама причина зачекати, як і натиснута
                        # людиною пауза, тому й стоїть поруч із нею.
                        self._cool_down()
                        if self._cancel_event.is_set():
                            continue

                        chunk = carry + raw.read(max(0, bytes_per_chunk - len(carry)))
                        if not chunk:
                            break
                        is_last = consumed + len(chunk) >= total_bytes

                        if not is_last and len(chunk) >= TAIL_SEARCH_SEC * SAMPLE_RATE * 2:
                            split = find_quiet_split(chunk)
                            to_transcribe, carry = chunk[:split], chunk[split:]
                        else:
                            to_transcribe, carry = chunk, b""
                        if not to_transcribe:
                            # A degenerate split; push everything through as-is.
                            to_transcribe, carry = chunk, b""

                        if is_clearly_silent(to_transcribe):
                            text, meta, err = None, {}, None
                        else:
                            # 🔴 11.09.2026: verbose_json замість простого тексту —
                            # заради меж сегментів і слів із часом. Модель, мова й
                            # промт ті самі, змінюється лише формат відповіді.
                            text, meta, err = transcribe_meeting(
                                pcm_to_wav(to_transcribe), self._mode, self._prompt
                            )
                        if err is not None:
                            md.write(f"_— aborted: {err} —_\n")
                            md.flush()
                            self._on_error(err)
                            return

                        if text and text.strip():
                            start_sec = consumed / (SAMPLE_RATE * 2)
                            h, rem = divmod(int(start_sec), 3600)
                            m, s = divmod(rem, 60)
                            md.write(f"**[{h}:{m:02d}:{s:02d}]**\n\n{text.strip()}\n\n")
                            md.flush()
                            end_sec = (consumed + len(to_transcribe)) / (SAMPLE_RATE * 2)
                            side.write_parts(
                                text.strip(),
                                None,
                                f"{h}:{m:02d}:{s:02d}",
                                (round(start_sec, 2), round(end_sec, 2)),
                                (meta or {}).get("segments"),
                            )

                        consumed += len(to_transcribe)
                        # 🔴 06.09.2026: коли ввімкнено розділення, шкала НЕ сміє
                        # доходити до кінця на останньому шматку тексту — робота
                        # ще триває. автор бачив «готово» і чув кулер: «показує
                        # як готово, але хуй поймі чи готово насправді». Лишаємо
                        # хвіст під прохід по голосах.
                        self._on_progress(min(consumed / total_bytes, 1.0) * self._text_share)

                md.write("_— end —_\n")
                md.flush()
            # Розділення спікерів — ОКРЕМИМ файлом, після того як транскрипт уже
            # цілий на диску. Скасовану роботу не розділяємо: половина запису
            # дала б половину голосів, і це виглядало б як помилка розпізнавання.
            if self._diarize and not self._cancel_event.is_set():
                self._diarize_result(md_path, side.path, raw_path)
            self._on_progress(1.0)
            self._on_done(str(md_path))

        except Exception as exc:
            if md_path is not None:
                with contextlib.suppress(Exception), open(md_path, "a", encoding="utf-8") as md:
                    md.write(f"_— aborted: {exc} —_\n")
            self._on_error(str(exc))
        finally:
            if raw_path is not None:
                with contextlib.suppress(OSError):
                    os.unlink(raw_path)
            self._running = False


# ── Batch queue ──────────────────────────────────────────────────────────────

MEDIA_EXTS: frozenset[str] = frozenset(
    {
        ".mp3",
        ".m4a",
        ".wav",
        ".aac",
        ".flac",
        ".ogg",
        ".opus",
        ".wma",
        ".aiff",
        ".mp4",
        ".mov",
        ".mkv",
        ".avi",
        ".webm",
        ".m4v",
        ".mpg",
        ".mpeg",
        ".ts",
        ".flv",
        ".wmv",
        ".3gp",
    }
)


def scan_media(paths: list[str]) -> list[str]:
    """Expand directories recursively, keeping only media files by extension.
    Explicitly given files pass through as-is regardless of extension — the
    user picked them on purpose, and probe() is the real gatekeeper anyway.
    Deduplicated (by resolved path) and sorted; nonexistent paths dropped."""
    chosen: set[str] = set()
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            continue
        if p.is_dir():
            for child in p.rglob("*"):
                if child.is_file() and child.suffix.lower() in MEDIA_EXTS:
                    chosen.add(child.resolve().as_posix())
        elif p.is_file():
            chosen.add(p.resolve().as_posix())
    return sorted(chosen)


@dataclass
class QueueItem:
    id: int
    path: str
    name: str
    status: str  # pending | running | done | error | skipped | cancelled
    progress: float = 0.0
    phase: str = ""  # "" — розшифровка, "diarize" — прохід по голосах
    result_path: str = ""
    error: str = ""
    # ffprobe has already screened this file. Items added to a running queue
    # start unprobed and are screened at the next file boundary.
    probed: bool = field(default=False, repr=False)
    # A running item was removed/cancelled: its job fires on_done with the
    # partial transcript (kept), but the item must not read as "done".
    _will_cancel: bool = field(default=False, repr=False)


class FileTranscriptionQueue:
    """Sequential batch of FileTranscriptionJobs on one daemon worker thread.

    Sequential because there is a single whisper.cpp server — parallel jobs
    would fight over it. Every candidate is screened by ffprobe before it is
    transcribed (each probe has a 30 s timeout, so this happens on the worker,
    state "scanning") and the unusable ones are visibly skipped.

    The queue stays open: add() appends files to a run already in progress, and
    revives the worker if the previous run already finished. That is why the
    worker claims the next file and declares itself finished inside the *same*
    critical section add() uses — a file added at that exact instant is either
    picked up by the live worker or starts a fresh one, never stranded.

    One callback: on_change(snapshot), fired from worker threads after every
    meaningful change — marshalling to the main thread is the caller's job.
    pause() reaches the active job and takes effect after its in-flight Whisper
    request; between files the queue waits on its condition variable.
    """

    def __init__(
        self,
        paths: list[str],
        mode: str,
        prompt: str,
        on_change: Callable[[dict], None],
        diarize: bool = False,
        speakers: int = 0,
    ) -> None:
        self._mode = mode
        self._prompt = prompt
        # Як мова й підказка — фіксується на старті черги: перемикач, натиснутий
        # посеред прогону, інакше розділив би половину файлів, а половину ні.
        self._diarize = diarize
        self._speakers = int(speakers or 0)
        self._on_change = on_change
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._state = "idle"  # idle | scanning | running | pausing | paused | done | cancelled
        self._items: list[QueueItem] = []
        self._items_by_id: dict[int, QueueItem] = {}
        self._worker: threading.Thread | None = None
        self._worker_running = False
        # Bumped every time a worker is (re)started. The outgoing worker only
        # writes the terminal state if it is still the current generation, so a
        # revived queue can't be stamped "done" by the thread it replaced.
        self._generation = 0
        self._next_id = 0
        self._paused = False
        self._cancel_all_event = threading.Event()
        self._job_complete_event = threading.Event()
        self._current_job: FileTranscriptionJob | None = None
        self._current_item_id: int | None = None

        self._append_locked(paths)

    # ── public interface ─────────────────────────────────────────────────────

    def start(self) -> None:
        with self._lock:
            if self._worker_running:
                return
            self._worker_running = True
            self._generation += 1
            gen = self._generation
        self._spawn_worker(gen)

    def add(self, paths: list[str]) -> int:
        """Queue more files/folders, whether or not the queue is still running.

        Returns how many new items were appended. Paths already queued are
        ignored (re-picking a folder must not re-transcribe what is done), and
        a finished or cancelled queue is revived rather than replaced, so the
        earlier results stay on screen."""
        with self._lock:
            added = self._append_locked(paths)
            revive = bool(added) and not self._worker_running
            if revive:
                self._cancel_all_event.clear()
                self._paused = False
                self._state = "running"
                self._worker_running = True
                self._generation += 1
                gen = self._generation
            snap = self._make_snapshot()
        self._on_change(snap)
        if revive:
            self._spawn_worker(gen)
        elif added:
            # A live worker may be parked on the condition variable (paused, or
            # waiting between files) — wake it so the new work starts now.
            with self._cond:
                self._cond.notify_all()
        return added

    def _spawn_worker(self, gen: int) -> None:
        self._worker = threading.Thread(target=self._worker_run, args=(gen,), daemon=True)
        self._worker.start()

    def _append_locked(self, paths: list[str]) -> int:
        """Caller holds the lock (or is __init__). Appends deduplicated media
        files as pending items and returns how many were added. Items that
        previously failed or were skipped do not block a re-add — the user may
        be retrying after fixing the file."""
        known = {i.path for i in self._items if i.status not in ("error", "skipped")}
        added = 0
        for path in scan_media(paths):
            if path in known:
                continue
            known.add(path)
            self._next_id += 1
            item = QueueItem(
                id=self._next_id, path=path, name=os.path.basename(path), status="pending"
            )
            self._items.append(item)
            self._items_by_id[item.id] = item
            added += 1
        return added

    def pause(self) -> None:
        with self._lock:
            if self._state != "running":
                return
            self._paused = True
            if self._current_job is not None:
                self._current_job.pause()
                self._state = "pausing"
            else:
                self._state = "paused"
            snap = self._make_snapshot()
        self._on_change(snap)

    def resume(self) -> None:
        with self._lock:
            if self._state not in ("pausing", "paused"):
                return
            self._paused = False
            self._state = "running"
            if self._current_job is not None:
                self._current_job.resume()
            snap = self._make_snapshot()
        self._on_change(snap)
        with self._cond:
            self._cond.notify_all()

    def cancel_all(self) -> None:
        with self._lock:
            if self._current_item_id is not None:
                item = self._items_by_id.get(self._current_item_id)
                if item is not None and item.status == "running":
                    item._will_cancel = True
                if self._current_job is not None:
                    self._current_job.cancel()  # just sets an event — lock-safe
            for item in self._items:
                if item.status == "pending":
                    item.status = "cancelled"
            self._state = "cancelled"
            snap = self._make_snapshot()
        self._on_change(snap)
        self._cancel_all_event.set()
        with self._cond:
            self._cond.notify_all()

    def remove(self, item_id: int) -> None:
        """Drop one item: pending → cancelled; the running one → cancel its job
        (partial transcript survives). Finished/unknown ids are ignored."""
        job_to_cancel: FileTranscriptionJob | None = None
        with self._lock:
            item = self._items_by_id.get(item_id)
            if item is None:
                return
            if item.status == "pending":
                item.status = "cancelled"
            elif item.status == "running" and self._current_item_id == item_id:
                item._will_cancel = True
                job_to_cancel = self._current_job
            else:
                return
            snap = self._make_snapshot()
        self._on_change(snap)
        if job_to_cancel is not None:
            job_to_cancel.cancel()

    def snapshot(self) -> dict:
        with self._lock:
            return self._make_snapshot()

    # ── private ──────────────────────────────────────────────────────────────

    def _make_snapshot(self) -> dict:
        """Caller must hold the lock. total excludes skipped items so the
        "3/7" counter reflects files that can actually produce a transcript."""
        items_data = [
            {
                "id": i.id,
                "name": i.name,
                "path": i.path,
                "status": i.status,
                "progress": i.progress,
                "phase": i.phase,
                "result_path": i.result_path,
                "error": i.error,
            }
            for i in self._items
        ]
        done_count = sum(1 for i in self._items if i.status == "done")
        total = sum(1 for i in self._items if i.status != "skipped")
        return {"state": self._state, "items": items_data, "done_count": done_count, "total": total}

    def _claim_unprobed(self) -> QueueItem | None:
        """Next pending item ffprobe hasn't screened yet, moving the queue into
        "scanning" while such items exist. Only the initial batch shows as
        "scanning" — once transcription has begun the state stays "running", so
        a file added mid-run doesn't yank the UI back to a scanning banner."""
        with self._lock:
            item = next((i for i in self._items if i.status == "pending" and not i.probed), None)
            changed = False
            if item is not None and self._state in ("idle", "scanning"):
                changed, self._state = self._state != "scanning", "scanning"
            elif item is None and self._state == "scanning":
                changed, self._state = True, "running"
            snap = self._make_snapshot() if changed else None
        if snap is not None:
            self._on_change(snap)
        return item

    def _probe_item(self, item: QueueItem) -> None:
        _duration, err = probe(item.path)
        with self._lock:
            # remove() may have cancelled it while ffprobe ran — probing it
            # anyway must not overwrite "cancelled" with "skipped".
            if item.status == "pending":
                item.probed = True
                if err is not None:
                    item.status = "skipped"
                    item.error = err
            snap = self._make_snapshot()
        self._on_change(snap)

    def _worker_run(self, gen: int) -> None:
        while not self._cancel_all_event.is_set():
            # Screen candidates before transcribing them, so unusable files are
            # visibly skipped instead of failing mid-queue. Files added while
            # the queue runs join here and are screened exactly the same way.
            unprobed = self._claim_unprobed()
            if unprobed is not None:
                self._probe_item(unprobed)
                continue

            with self._cond:
                # A removed last item must let the queue finish even while it
                # is paused.  Otherwise the worker waits forever before it
                # gets a chance to discover that no pending work remains.
                while (
                    self._paused
                    and any(i.status == "pending" for i in self._items)
                    and not self._cancel_all_event.is_set()
                ):
                    self._cond.wait()
            if self._cancel_all_event.is_set():
                break

            with self._lock:
                item = next((i for i in self._items if i.status == "pending"), None)
                if item is None:
                    # Claiming work and going idle share this critical section
                    # with add(), which is what makes a concurrent add safe.
                    if self._generation == gen:
                        self._worker_running = False
                    break
                item.status = "running"
                item.progress = 0.0
                # The job must become cancellable in the same critical section
                # that marks the item running — otherwise remove()/cancel_all()
                # can observe "running" while _current_job is still None and
                # the cancel is silently lost.
                job = FileTranscriptionJob(
                    item.path,
                    self._mode,
                    on_progress=lambda p, iid=item.id: self._on_job_progress(iid, p),
                    on_done=lambda md, iid=item.id: self._on_job_done(iid, md),
                    on_error=lambda e, iid=item.id: self._on_job_error(iid, e),
                    prompt=self._prompt,
                    on_paused=self._on_job_paused,
                    diarize=self._diarize,
                    on_phase=lambda ph, iid=item.id: self._on_job_phase(iid, ph),
                    speakers=self._speakers,
                )
                self._current_job = job
                self._current_item_id = item.id
                self._job_complete_event.clear()
                snap = self._make_snapshot()
            self._on_change(snap)

            job.start()
            self._job_complete_event.wait()
            with self._lock:
                self._current_job = None
                self._current_item_id = None

        with self._lock:
            if self._generation != gen:
                return  # replaced by a revived worker — its state is the live one
            self._worker_running = False
            if self._cancel_all_event.is_set():
                for item in self._items:
                    if item.status == "pending":
                        item.status = "cancelled"
                self._state = "cancelled"
            else:
                self._state = "done"
            snap = self._make_snapshot()
        self._on_change(snap)

    # Job callbacks arrive on the job's worker thread.

    def _on_job_progress(self, item_id: int, progress: float) -> None:
        with self._lock:
            item = self._items_by_id.get(item_id)
            if item is None:
                return
            item.progress = progress
            snap = self._make_snapshot()
        self._on_change(snap)

    def _on_job_phase(self, item_id: int, phase: str) -> None:
        with self._lock:
            item = self._items_by_id.get(item_id)
            if item is None:
                return
            item.phase = phase
            snap = self._make_snapshot()
        self._on_change(snap)

    def _on_job_paused(self) -> None:
        with self._lock:
            if not self._paused or self._state != "pausing":
                return
            self._state = "paused"
            snap = self._make_snapshot()
        self._on_change(snap)

    def _on_job_done(self, item_id: int, result_path: str) -> None:
        with self._lock:
            item = self._items_by_id.get(item_id)
            if item is None:
                return
            item.result_path = result_path
            item.status = "cancelled" if item._will_cancel else "done"
            snap = self._make_snapshot()
        self._on_change(snap)
        self._job_complete_event.set()
        with self._cond:
            self._cond.notify_all()

    def _on_job_error(self, item_id: int, error: str) -> None:
        with self._lock:
            item = self._items_by_id.get(item_id)
            if item is None:
                return
            item.status = "error"
            item.error = error
            snap = self._make_snapshot()
        self._on_change(snap)
        self._job_complete_event.set()
