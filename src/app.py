"""Entry point. Voice-typing business logic, free of platform-specific code.

Event flow:
  Caps Lock (tap 1) → start recording
  Caps Lock (tap 2) → stop → Whisper → clipboard → Cmd+V → restore clipboard

Platform-specific adapters (hotkey, paste, tray) live in pysar.backend.
"""

import contextlib
import queue
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from . import diarize, postprocessor, server, sounds, thermal
from .audiodev import default_output_device, output_is_running
from .backend import HotkeyListener, Paster, TranscriptWindow, Tray, login_item_enabled
from .config import (
    CANCEL_UNDO_SEC,
    DEFAULT_MODE,
    DICTATION_AUTOSTOP_MIN,
    IDLE_ICON_FALLBACK,
    INSERTED_PILL_SEC,
    LANG_SEED,
    MAX_PROFILE_SETS,
    MENU_MODES,
    MIC_SILENT_AFTER_SEC,
    MIC_SILENT_RMS,
    MODE_ICONS,
    MODE_LABELS,
    MODES,
    PASTE_LAST_HOTKEY,
    binding_label,
    is_bindable,
    set_hotkey_bindings,
)
from . import enhance_guard, self_correct
from .i18n import t
from .meetingfilter import MeetingFilter
from .paths import data_dir
from .pill import CancelWindow, LastText, PillState, SilenceWatch, autostop_due
from .profiles import (
    STYLE_PRESETS,
    compose_prompt,
    compose_style_prompt,
    enhance_plan,
    import_conflicts,
    merge_profiles,
    parse_imported,
    regroup_active,
    remove_profile,
    style_anchor,
    style_example,
    upsert_profile,
)
from .recorder import AudioRecorder, list_input_devices
from .recordings import (
    KEEP_LAST_OPTIONS,
    MEETING_KEEP_ALL,
    MEETING_KEEP_OPTIONS,
    dataset_dir,
    load_settings,
    meetings_dir,
    prune_meetings,
    recordings_dir,
    save_dataset_clip,
    save_recording,
    save_settings,
)
from .syscap import SystemAudioRecorder, displays_present, mic_pinning_supported
from .transcriber import is_alive, transcribe, transcribe_meeting
from .transcripts import TranscriptFile, set_transcripts_dir
from .tray_state import ERR_MIC, ERR_WHISPER, TrayKind


def _mic_uid_for_name(name: str | None) -> str | None:
    """CoreAudio unique ID of the input device shown as *name* in the menu.

    ScreenCaptureKit pins its microphone by UID, not by the human-readable name
    sounddevice reports, so the menu choice has to be translated before it can
    reach the capture. Unknown name (device unplugged, renamed) → None, which
    means "system default" — the old behaviour, not a crash.
    """
    if not name:
        return None
    try:
        import AVFoundation

        devices = (
            AVFoundation.AVCaptureDevice.devicesWithMediaType_(AVFoundation.AVMediaTypeAudio) or []
        )
        for dev in devices:
            if str(dev.localizedName()) == name:
                return str(dev.uniqueID())
    except Exception as e:
        print(f"⚠️ could not resolve mic UID for {name!r}: {e}")
    return None


class VoiceTyper:
    # Class-level default: tests (and any partially built instance) that reach
    # _process_segment without __init__ must see "no Esc pressed".
    _cancel_req = False
    _pill_gen = 0

    def __init__(self):
        # Persisted settings (off by default — audio stays in memory).
        self._settings = load_settings()
        # Transcript output folder, before anything can write one. Empty/missing
        # keeps the built-in location; an unreachable folder falls back at write
        # time rather than resetting the user's choice.
        set_transcripts_dir(self._settings.get("transcripts_dir") or None)

        # Restore the last-used language; fall back if the stored code is unknown.
        saved_mode = self._settings.get("mode", DEFAULT_MODE)
        self._mode = saved_mode if saved_mode in MODES else DEFAULT_MODE
        # UI language for status-line strings (kept in sync via _on_set_lang).
        self._ui_lang = self._settings.get("ui_lang", "uk")

        self._recorder = AudioRecorder(device=self._settings.get("mic"))
        self._paster = Paster()
        # Dictation pill state (04.12.2026): the last text (memory + one file that
        # is overwritten — never a journal), the Esc/"Undo" window, mic-silence
        # watch, and the ticker/auto-stop bookkeeping.
        self._last = LastText(data_dir() / "last_text.json")
        self._cancel = CancelWindow(CANCEL_UNDO_SEC)
        self._silence = SilenceWatch(MIC_SILENT_AFTER_SEC, MIC_SILENT_RMS)
        self._pill_gen = 0  # bumped on every pill change; delayed hides check it
        self._rec_started = 0.0
        self._cancel_req = False  # Esc pressed while recognizing / mid-stream
        self._autostop_timer: threading.Timer | None = None
        self._ticker_stop = threading.Event()
        self._recording = False
        self._busy = False  # blocks re-entry while a transcription is in flight
        self._streaming = False  # this session uses the streaming path
        # Streaming session state (set up per session in _start_streaming).
        self._seg_queue: queue.Queue | None = None
        self._seg_worker: threading.Thread | None = None
        self._first_typed = False
        self._stream_err: str | None = None
        self._typed_chars = 0

        # "Transcribe everything": system audio + mic → live transcript window +
        # file. A separate on/off capture, independent of the dictation hotkey,
        # built lazily on first use so the normal dictation path pays nothing.
        self._meeting = False
        self._meeting_mic = False  # is the running capture holding the mic?
        self._meeting_stopping = False  # drain in progress — no new capture yet
        self._sysrec: SystemAudioRecorder | None = None
        self._transcript_window: TranscriptWindow | None = None
        self._transcript_file: TranscriptFile | None = None
        self._meeting_queue: queue.Queue | None = None
        self._meeting_worker: threading.Thread | None = None
        self._meeting_tails: dict[str | None, str] = {}  # per-source rolling context
        self._meeting_server_down = False
        # Watchdog & capture-recover guards (08.07 / 15.07 / 23.07 regressions).
        # Reentrant: the restart-cap path calls _stop_meeting from *inside* the
        # lock, and _stop_meeting takes it too (so a recover can never start a
        # fresh capture behind a stop that's already draining — orphan stream
        # holding the mic, segments falling into a dead queue).
        self._recover_lock = threading.RLock()  # serialises watchdog + error recover
        self._watchdog_stop = threading.Event()  # signals the watchdog to exit
        self._watchdog_thread: threading.Thread | None = None
        self._meeting_recover_count = 0  # restarts in the current window
        self._meeting_recover_window_start = 0.0  # monotonic start of that window
        self._mute_recover_streak = 0  # consecutive digital-silence recoveries
        self._capture_output_device = None  # CoreAudio output device at capture start
        self._capture_started_at = 0.0  # monotonic start of the CURRENT capture stream

        # Сторож тепла піднімається ПЕРШИМ: інакше перший же важкий прогін
        # після старту пішов би з дефолтним режимом, а не з обраним людиною.
        thermal.gate().set_mode(self._settings.get("thermal_mode", "normal"))
        thermal.gate().set_scope("meeting", bool(self._settings.get("thermal_meeting", True)))
        thermal.gate().set_scope("files", bool(self._settings.get("thermal_ft", True)))
        self._tray = Tray(
            modes=[(code, MODE_LABELS[code]) for code in MENU_MODES],
            current_mode=self._mode,
            on_mode_select=self._on_mode_select,
            save_recordings=self._settings["save_recordings"],
            keep_last=self._settings["keep_last"],
            keep_last_options=KEEP_LAST_OPTIONS,
            on_toggle_save=self._on_toggle_save,
            on_set_keep_last=self._on_set_keep_last,
            tts_dataset=self._settings["tts_dataset"],
            on_toggle_dataset=self._on_toggle_dataset,
            dataset_dir=str(dataset_dir()),
            recordings_dir=str(recordings_dir()),
            meetings_dir=str(meetings_dir()),
            profiles=self._settings["profiles"],
            active_profiles=self._settings["active_profiles"],
            on_toggle_profile=self._on_toggle_profile,
            on_import_profiles=self._on_import_profiles,
            on_save_profile=self._on_save_profile,
            on_delete_profile=self._on_delete_profile,
            mics=list_input_devices(),
            current_mic=self._settings.get("mic"),
            on_select_mic=self._on_select_mic,
            launch_at_login=self._initial_launch_at_login(),
            on_toggle_login=self._on_toggle_login,
            ui_theme=self._settings.get("ui_theme", "auto"),
            on_set_theme=self._on_set_theme,
            ui_lang=self._settings.get("ui_lang", "uk"),
            on_set_lang=self._on_set_lang,
            dictation_mode=self._settings.get("dictation_mode", "batch"),
            on_set_dictation_mode=self._on_set_dictation_mode,
            sound_cues=bool(self._settings.get("sound_cues", True)),
            sound_cues_volume=self._settings.get("sound_cues_volume", "normal"),
            on_set_sound_cues=self._on_set_sound_cues,
            on_set_sound_cues_volume=self._on_set_sound_cues_volume,
            sound_cues_meeting=bool(self._settings.get("sound_cues_meeting", True)),
            on_set_sound_cues_meeting=self._on_set_sound_cues_meeting,
            whisper_mode=bool(self._settings.get("whisper_mode", False)),
            on_set_whisper_mode=self._on_set_whisper_mode,
            hotkey=self._settings["hotkey"],
            lang_hotkeys=self._settings["lang_hotkeys"],
            on_capture_hotkey=self._on_capture_hotkey,
            on_clear_hotkey=self._on_clear_hotkey,
            profile_sets=self._settings["profile_sets"],
            on_save_set=self._on_save_set,
            on_delete_set=self._on_delete_set,
            on_activate_set=self._on_activate_set,
            on_paste_last=self._on_paste_last,
            on_pill_action=self._on_pill_action,
            last_provider=self._last.get,
            on_start_whisper=self._on_start_whisper,
            on_toggle_meeting=self._on_toggle_meeting,
            meeting_capture_mic=self._settings.get("meeting_capture_mic", True),
            meeting_save_file=self._settings.get("meeting_save_file", True),
            meeting_on_top=self._settings.get("meeting_on_top", False),
            meeting_mode=self._settings.get("meeting_mode"),
            meeting_prompt=self._settings.get("meeting_prompt", ""),
            meeting_prompt_source=self._settings.get("meeting_prompt_source", "custom"),
            meeting_source_mode=self._settings.get("meeting_source_mode", "off"),
            meeting_diarize=self._settings.get("meeting_diarize", True),
            ft_diarize=self._settings.get("ft_diarize", False),
            diar_status_provider=diarize.status,
            on_set_meeting_diarize=self._on_set_meeting_diarize,
            on_set_ft_diarize=self._on_set_ft_diarize,
            diar_speakers=self._settings.get("diar_speakers", 0),
            on_set_diar_speakers=self._on_set_diar_speakers,
            diar_mic=bool(self._settings.get("diar_mic", False)),
            on_set_diar_mic=self._on_set_diar_mic,
            thermal_mode=self._settings.get("thermal_mode", "normal"),
            on_set_thermal_mode=self._on_set_thermal_mode,
            thermal_meeting=bool(self._settings.get("thermal_meeting", True)),
            on_set_thermal_meeting=self._on_set_thermal_meeting,
            thermal_ft=bool(self._settings.get("thermal_ft", True)),
            on_set_thermal_ft=self._on_set_thermal_ft,
            on_diar_install=self._on_diar_install,
            meeting_hidden=self._settings.get("meeting_hidden", False),
            meeting_island_opacity=self._settings.get("meeting_island_opacity", 0.92),
            meeting_keep_last=self._settings.get("meeting_keep_last", MEETING_KEEP_ALL),
            meeting_keep_options=MEETING_KEEP_OPTIONS,
            on_set_meeting_keep=self._on_set_meeting_keep,
            on_set_meeting_mic=self._on_set_meeting_mic,
            on_set_meeting_save=self._on_set_meeting_save,
            on_set_meeting_on_top=self._on_set_meeting_on_top,
            on_set_meeting_lang=self._on_set_meeting_lang,
            on_set_meeting_prompt=self._on_set_meeting_prompt,
            on_set_meeting_prompt_source=self._on_set_meeting_prompt_source,
            on_set_meeting_source_mode=self._on_set_meeting_source_mode,
            on_set_meeting_hidden=self._on_set_meeting_hidden,
            on_set_meeting_opacity=self._on_set_meeting_opacity,
            ft_prompt=self._settings.get("ft_prompt", ""),
            ft_prompt_source=self._settings.get("ft_prompt_source", "auto"),
            on_set_ft_prompt=self._on_set_ft_prompt,
            on_set_ft_prompt_source=self._on_set_ft_prompt_source,
            saved_prompts=self._settings.get("saved_prompts", []),
            on_save_saved_prompt=self._on_save_saved_prompt,
            on_delete_saved_prompt=self._on_delete_saved_prompt,
            enhance_enabled=self._settings.get("enhance_enabled", False),
            enhance_model=self._settings.get("enhance_model", ""),
            enhance_style=self._settings.get("enhance_style", "custom"),
            on_set_enhance_enabled=self._on_set_enhance_enabled,
            on_set_enhance_model=self._on_set_enhance_model,
            on_set_enhance_style=self._on_set_enhance_style,
            enhance_status_provider=self._enhance_status,
            on_set_transcripts_dir=self._on_set_transcripts_dir,
            on_hist_set_last=self._on_hist_set_last,
        )

        # Raise the Input Monitoring / Accessibility system prompts ourselves —
        # macOS never shows them from CGEventTapCreate or a failed paste, so a
        # fresh (or re-signed) .app would otherwise die silently: hotkeys idle,
        # user never asked. Mic and Screen Recording prompt on first use as-is.
        threading.Thread(target=self._request_permissions, daemon=True).start()

        # Hotkey listener is blocking — runs in its own thread. Bindings come from
        # settings and can be re-captured live (set_bindings), no relaunch needed.
        # Profile sets add ⌃⌥<digit> combos alongside the toggle and language keys.
        self._listener = HotkeyListener(
            self._settings["hotkey"],
            self._settings["lang_hotkeys"],
            set_hotkey_bindings(self._settings["profile_sets"]),
        )
        threading.Thread(
            target=self._listener.start,
            args=(self._on_toggle, self._on_mode_select, self._on_activate_set),
            kwargs={"on_paste_last": self._on_paste_last},
            daemon=True,
        ).start()

        # Whisper-server health check at startup.
        threading.Thread(target=self._check_whisper, daemon=True).start()

        # Моделі розділення спікерів — фоном, ще до першої зустрічі.
        threading.Thread(target=self._prefetch_diar, daemon=True).start()

        # Show the active language in the menu bar from the start.
        self._tray.set_title(self._idle_title())
        # Маркери «йде запис» від мертвих процесів — геть (Історія не бреше про стару зустріч).
        with contextlib.suppress(Exception):
            from .history import clear_stale_live

            clear_stale_live()

    def run(self) -> None:
        self._tray.run()

    def _t(self, key: str, **kw) -> str:
        """Localized status-line string in the current app language (see i18n.py)."""
        return t(self._ui_lang, key, **kw)

    def _idle_title(self) -> str:
        """Menu-bar glyph when idle — the active language's flag, or the meeting
        glyph while a capture is running (a dictation finishing mid-meeting must
        not repaint the title back to a flag)."""
        if self._meeting:
            return "🎧"
        return MODE_ICONS.get(self._mode, IDLE_ICON_FALLBACK)

    # ── Hotkey ───────────────────────────────────────────────────────────────
    def _cue(self, kind: str) -> None:
        """Quiet start/stop/cancel sound. Silent during a meeting capture, never raises."""
        try:
            if self._meeting or not self._settings.get("sound_cues", True):
                return
            sounds.play(kind, self._settings.get("sound_cues_volume", "normal"))
        except Exception:
            pass

    def _meeting_cue(self, kind: str, wait: bool = False) -> None:
        """Start/stop cue for a meeting capture. Called while NO capture is running
        (before start / after stop), so it can never reach the recording. With
        wait=True blocks for the cue length + a tail so the capture opens after it."""
        try:
            if not self._settings.get("sound_cues_meeting", True):
                return
            sounds.play(kind, self._settings.get("sound_cues_volume", "normal"))
            if wait:
                time.sleep(sounds.duration(kind) + 0.2)
        except Exception:
            pass

    def _on_toggle(self) -> None:
        if self._busy:
            return
        # Dictation may run alongside a meeting capture as long as the capture
        # isn't taking the mic itself (system-audio-only, e.g. transcribing a
        # video) — the whisper server is serialized in transcriber.py, so the
        # two paths no longer compete. When the capture DOES hold the mic, the
        # dictated speech would land in the transcript too; refuse loudly
        # instead of the old silent ignore.
        if self._meeting and not self._recording and self._meeting_mic:
            self._tray.set_status(self._t("st.micBusyMeeting"))
            self._tray.show_hud(self._t("hud.micBusyMeeting"), "error")
            threading.Timer(1.6, self._tray.hide_hud).start()
            return

        if not self._recording:
            self._recording = True
            # Remember the focused app now, so the result pastes back here even if
            # the user clicks away during a slow transcription.
            self._paste_target = self._paster.capture_target()
            self._streaming = self._settings.get("dictation_mode", "batch") == "streaming"
            # Lazy-start whisper: standby's jetsam reaps the server overnight on
            # 8 GB. Warm it up now, while the user is speaking, so it's ready by
            # the time they stop (no background daemon — it dies with the app).
            self._warm_whisper()
            self._tray.set_title("🔴")
            self._tray.set_status(self._t("st.recording"))
            # Read the dataset toggle at the top of every take, so flipping it in
            # Settings takes effect on the next dictation and never mid-recording.
            self._recorder.set_dataset(bool(self._settings.get("tts_dataset")))
            self._cancel.expire()  # a new take supersedes a pending "Undo"
            self._cancel_req = False
            # Start cue goes out BEFORE the mic opens (NSSound is async) and the
            # recorder blanks the first cue-length of audio, so it never reaches
            # whisper or the segmenter.
            cue_on = bool(self._settings.get("sound_cues", True)) and not self._meeting
            self._recorder.whisper_mode = bool(self._settings.get("whisper_mode", False))
            self._recorder.head_mute_sec = (sounds.duration("start") + 0.12) if cue_on else 0.0
            if cue_on:
                self._cue("start")
            if self._streaming:
                self._start_streaming()
            else:
                self._recorder.start()
            self._pill_begin()
        else:
            self._recording = False
            self._busy = True
            self._pill_stop_listening()
            self._tray.set_title("⏳")
            self._tray.set_status(self._t("st.transcribing"))
            target = self._finish_streaming if self._streaming else self._finish
            threading.Thread(target=target, daemon=True).start()

    # ── Dictation pill ────────────────────────────────────────────────────────
    def _flag_code(self) -> str:
        return MODES.get(self._mode, MODES[DEFAULT_MODE])["language"]

    def _keys_label(self) -> str:
        return binding_label(PASTE_LAST_HOTKEY["keycode"], PASTE_LAST_HOTKEY["mods"])

    def _pill(self, state, **ctx) -> int:
        """Show the pill in `state`; returns a generation token for delayed hides."""
        self._pill_gen += 1
        self._pill_problem = PillState.coerce(state) in (PillState.MIC_SILENT, PillState.ERROR)
        ctx.setdefault("keys", self._keys_label())
        self._tray.show_pill(state, **ctx)
        return self._pill_gen

    def _pill_hide_later(self, sec: float, gen: int) -> None:
        """Hide the pill after `sec` — but only if nothing newer replaced it."""

        def _go() -> None:
            if self._pill_gen == gen:
                self._pill_idle()

        t = threading.Timer(sec, _go)
        t.daemon = True
        t.start()

    def _pill_idle(self) -> None:
        self._pill_gen += 1
        self._tray.hide_hud()
        self._tray.disarm_escape()
        # A pill-borne problem (mic-silent / take error) must not outlive the pill:
        # the tray hero kept «Тиша» until the next take (04.12.2026).
        if getattr(self, "_pill_problem", False):
            self._pill_problem = False
            with contextlib.suppress(Exception):
                self._tray.set_state(TrayKind.READY)

    def _pill_begin(self) -> None:
        """Recording started: pill with live bars, Esc armed, ticker + auto-stop."""
        self._rec_started = time.time()
        self._silence.reset()
        self._ticker_stop.clear()
        self._pill(PillState.LISTENING, elapsed=0.0, flag=self._flag_code())
        self._tray.arm_escape(self._on_esc)
        threading.Thread(target=self._ticker_loop, daemon=True).start()
        if self._autostop_timer is not None:
            self._autostop_timer.cancel()
        if DICTATION_AUTOSTOP_MIN > 0:
            self._autostop_timer = threading.Timer(DICTATION_AUTOSTOP_MIN * 60.0, self._autostop)
            self._autostop_timer.daemon = True
            self._autostop_timer.start()

    def _pill_stop_listening(self) -> None:
        self._ticker_stop.set()
        if self._autostop_timer is not None:
            self._autostop_timer.cancel()
            self._autostop_timer = None
        sec = max(0, int(time.time() - self._rec_started))
        self._pill(PillState.RECOGNIZING, sec=sec, progress=None)

    def _ticker_loop(self) -> None:
        """10 Hz while recording: level bars + timer; flips to mic-silent when the
        bars have been frozen for MIC_SILENT_AFTER_SEC."""
        was_silent = False
        while not self._ticker_stop.wait(0.1):
            if not self._recording:
                break
            level = self._recorder.level()
            elapsed = time.time() - self._rec_started
            silent = self._silence.feed(level)
            if silent != was_silent:
                was_silent = silent
                self._pill(
                    PillState.MIC_SILENT if silent else PillState.LISTENING,
                    elapsed=elapsed,
                    flag=self._flag_code(),
                )
            else:
                self._tray.pill_level(level, elapsed)

    def _autostop(self) -> None:
        """Anti-stuck Caps Lock: a take this long is stopped, with a visible note."""
        if not self._recording or not autostop_due(
            self._rec_started, time.time(), DICTATION_AUTOSTOP_MIN
        ):
            return
        self._pill(
            PillState.ERROR,
            title=self._t("pill.autostop", min=DICTATION_AUTOSTOP_MIN),
            sub=self._t("pill.autostopSub"),
        )
        time.sleep(1.8)
        if self._recording:
            self._on_toggle()

    def _on_esc(self) -> None:
        """Esc while the pill is alive. Listening -> stop capturing, keep the audio
        for "Undo" (5 s). Recognizing -> drop the result, keep the audio the same way."""
        if self._recording:
            self._recording = False
            self._busy = True
            self._ticker_stop.set()
            if self._autostop_timer is not None:
                self._autostop_timer.cancel()
                self._autostop_timer = None
            self._cancel_req = True
            wav = self._recorder.cancel()
            self._cue("cancel")
            if self._streaming:
                if self._seg_queue is not None:
                    self._seg_queue.put(None)
                if self._seg_worker is not None:
                    self._seg_worker.join(timeout=30)
                # Sentences already typed live can't be taken back; "Undo" would
                # double them, so it is offered only when nothing went into a field.
                if self._first_typed or getattr(self, "_buffered", []):
                    wav = None
            self._tray.set_title(self._idle_title())
            self._tray.set_status(self._t("pill.cancelled"))
            self._busy = False
            self._begin_cancel_window(wav)
        elif self._busy and not self._streaming:
            self._cancel_req = True  # _finish checks it before pasting

    def _begin_cancel_window(self, wav: bytes | None) -> None:
        if not self._cancel.arm(wav):
            self._pill_idle()  # under 0.5 s: dropped silently
            return
        gen = self._pill(PillState.CANCELLED, ring=1.0, secs_left=int(CANCEL_UNDO_SEC))
        self._tray.disarm_escape()

        def _countdown() -> None:
            while self._pill_gen == gen:
                left = self._cancel.remaining()
                if left <= 0:
                    break
                self._tray.show_pill(
                    PillState.CANCELLED, ring=left / CANCEL_UNDO_SEC, secs_left=int(left) + 1
                )
                time.sleep(0.25)
            if self._pill_gen == gen:
                self._cancel.expire()
                self._pill_idle()

        threading.Thread(target=_countdown, daemon=True).start()

    def _on_pill_action(self, action: str) -> None:
        rec = self._last.get()
        if action == "undo":
            wav = self._cancel.undo()
            if wav is None or self._busy:
                return
            self._busy = True
            self._cancel_req = False
            self._paste_target = self._paster.capture_target()
            self._pill(PillState.RECOGNIZING, sec=int(len(wav) / 32000), progress=None)
            self._tray.arm_escape(self._on_esc)
            self._tray.set_title("⏳")
            threading.Thread(target=self._process_wav, args=(wav,), daemon=True).start()
        elif action == "stop":  # red button on the pill / tray menu / popover
            if self._recording:
                self._on_toggle()
        elif action == "cancel":  # «esc» key drawn on the pill
            self._on_esc()
        elif action == "paste_again":
            self._on_paste_last()
        elif action == "copy":
            if rec is not None:
                self._paster.set_clipboard(rec.text)
            self._pill_idle()
        elif action == "copy_last":  # tray popover «Copy»: clipboard only, the pill stays as is
            if rec is not None:
                self._paster.set_clipboard(rec.text)
        elif action == "close":
            self._pill_idle()
        elif action == "pick_mic":
            self._tray.open_mic_settings()

    def _onboarding_take(self, text: str) -> bool:
        """While onboarding step 2 is open the text goes into its field directly."""
        with contextlib.suppress(Exception):
            from .backend.settings_window import deliver_onboarding_text

            if deliver_onboarding_text(text):
                self._last.set(text, "Pysar", inserted=True)
                self._pill_idle()
                return True
        return False

    def _deliver(self, text: str, target, dur: float | None = None) -> bool:
        """Paste `text`, record it as the last dictation, show the honest outcome."""
        if self._onboarding_take(text):
            return True
        app_name = target.get("name", "?") if isinstance(target, dict) else "?"
        if self._no_input_field(target):
            # No active input field: don't fire a blind ⌘V — show the text on a card.
            with contextlib.suppress(Exception):
                self._paster.set_clipboard(text)
            self._last.set(text, app_name, inserted=False)
            self._tray.disarm_escape()
            self._pill(PillState.TEXTCARD, text=text)  # stays until closed / next take
            return False
        pasted = self._paster.paste_text(text, target)
        self._last.set(text, app_name, inserted=pasted)
        self._tray.disarm_escape()
        if pasted:
            gen = self._pill(PillState.INSERTED, app=app_name, fly=" ".join(text.split())[:40])
            self._pill_hide_later(INSERTED_PILL_SEC, gen)
        else:
            self._pill(PillState.CLIPBOARD, preview=text.replace("\n", " ")[:120])
            self._pill_hide_later(15.0, self._pill_gen)
        return pasted

    def _no_input_field(self, target) -> bool:
        """True when the take was captured with no focused AX element AND nothing
        editable is focused now (never guesses on read errors)."""
        try:
            if not isinstance(target, dict):
                return False
            # 05.12.2026: Finder / стіл / вікно Писаря мають AX-елемент (ax=yes) і
            # раніше проходили як «є поле» → «Вставлено» без вставки.
            classify = getattr(self._paster, "classify_focus", None)
            if classify is not None and classify(target) == "not_text":
                return True
            if target.get("ax") is not None:
                return False
            return not self._paster.has_editable_focus(target)
        except Exception:  # noqa: BLE001
            return False

    def _log_dictation(self, text, original, target, lang, inserted, mode) -> None:
        """Журнал диктовок (history/*.jsonl): текст лишається, поки автор сам не
        видалить. Збій журналу не чіпає диктовку."""
        try:
            from . import history

            app_name = target.get("name", "?") if isinstance(target, dict) else "?"
            active = list(self._settings.get("active_profiles", {}).get(lang, []))
            history.record_dictation(
                text, original=original, app=app_name, lang=lang,
                profiles=active, inserted=inserted, mode=mode,
            )
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ history log failed: {e}")

    def _on_hist_set_last(self, text: str) -> None:
        """З Історії: зробити текст «останньою диктовкою» (⌃⌘V вставить його)."""
        self._last.set(text, "history", inserted=False)

    def _on_paste_last(self) -> None:
        """⌃⌘V / menu "Paste again": the last dictation into whatever is focused now."""
        rec = self._last.get()
        if rec is None:
            gen = self._pill(PillState.ERROR, title=self._t("pill.nothingLast"), sub="")
            self._pill_hide_later(2.0, gen)
            return
        # Our own UI (popover, menu, pill) may be frontmost now: go to the last external app.
        cap = getattr(self._paster, "capture_paste_target", None) or self._paster.capture_target
        self._deliver(rec.text, cap())

    def _maybe_enhance(self, text: str, lang: str) -> str:
        """Post-dictation LLM styling (postprocessor.py) when enabled. Any
        failure returns the ORIGINAL text — dictation never blocks on the LLM."""
        if not self._settings.get("enhance_enabled"):
            return text
        self._tray.set_title("✨")
        self._tray.set_status(self._t("st.enhancing"))
        # The HUD is the only feedback surface the user actually sees mid-flow —
        # the menu status line is invisible until the menu is opened.
        self._pill(PillState.ENHANCING, progress=None)
        preset = self._settings.get("enhance_style", "custom")
        model = self._settings.get("enhance_model", "")
        # Active profile's enhance block wins; the global preset is the fallback.
        plan = enhance_plan(
            self._settings["profiles"],
            self._settings["active_profiles"].get(lang, []),
            lang,
            preset,
            model,
        )
        style = plan["style"]
        # Rule-based self-corrections run BEFORE the LLM (reliable templates only).
        pre = self_correct.apply_self_corrections(text)
        t0 = time.time()
        result, err = postprocessor.enhance(
            pre, style, model, example=plan["example"], anchor_hint=plan["anchor"]
        )
        dur = time.time() - t0
        if err:
            print(f"⚠️ enhance failed ({model}, {dur:.1f}s): {err}")
            self._tray.set_status(f"⚠️ {err[:60]}")
            self._tray.notify(
                "Pysar", self._t("notif.enhanceFailTitle"), self._t("notif.enhanceFailMsg")
            )
            return text
        if result:
            # Code-level safety net: lost negation / invented number / prompt
            # leak / language switch / absurd length -> paste the ORIGINAL.
            checked, why = enhance_guard.guard_enhance(
                text, result, plan["level"], postprocessor.leak_sources(style, plan["example"])
            )
            if why:
                print(f"🛡 enhance rolled back ({model}, level={plan['level']}): {why}")
                # 04.12: no raw reason code / emoji in the tray; keep the
                # rule-based self-corrections (safe) instead of the raw text.
                return pre
            result = checked
        if result and preset == "emoji":
            # 4B models can't hold the 1–3 emoji limit on long texts however
            # the prompt is phrased — the cap is enforced in code (bench v4–v6).
            result = postprocessor.limit_emoji(result)
        print(f"✨ enhance ok ({model}, {dur:.1f}s): {len(text)} → {len(result or '')} chars")
        # The HUD is easy to miss; the user must always learn the pasted text
        # is an LLM rewrite, not their verbatim dictation.
        self._tray.notify("Pysar", self._t("notif.enhanceOkTitle"), self._t("notif.enhanceOkMsg"))
        return result or text

    def _save_dataset_pair(self, text: str, lang: str) -> None:
        """Archive the take's full-band audio with its raw transcript, when the
        TTS-dataset toggle is on. Never let this break dictation."""
        if not self._settings.get("tts_dataset"):
            return
        try:
            raw = self._recorder.raw_wav()
            if raw:
                save_dataset_clip(raw, text, lang=lang, rate=self._recorder.raw_rate())
        except Exception as e:
            print(f"⚠️ save_dataset_clip failed: {e}")

    def _finish(self) -> None:
        try:
            wav = self._recorder.stop()
            self._cue("stop")
            if wav is None:
                self._tray.set_status(self._t("st.tooShort"))
                self._tray.set_title(self._idle_title())
                self._pill_idle()
                return
            self._process_wav(wav)
        finally:
            self._busy = False

    def _process_wav(self, wav: bytes) -> None:
        """Recognize a finished take and deliver it. Also the "Undo" path: the audio
        of a cancelled take is run through here again."""
        try:
            # Persist the audio BEFORE transcribing, so a failed/aborted run is
            # recoverable (re-transcribe later instead of re-speaking). Never let
            # a save error break dictation.
            if self._settings["save_recordings"]:
                try:
                    save_recording(wav, self._settings["keep_last"])
                except Exception as e:
                    print(f"⚠️ save_recording failed: {e}")

            # Compose the whisper prompt from this language's active profile group.
            lang = MODES.get(self._mode, MODES[DEFAULT_MODE])["language"]
            active = self._settings["active_profiles"].get(lang, [])
            prompt = compose_prompt(self._settings["profiles"], active, lang)

            t0 = time.time()
            text, err = transcribe(wav, mode=self._mode, prompt=prompt)
            dur = time.time() - t0

            if self._cancel_req:  # Esc while recognizing: drop the result, keep the audio
                self._cancel_req = False
                self._tray.set_title(self._idle_title())
                self._busy = False
                self._begin_cancel_window(wav)
                return
            if err:
                self._tray.set_status(f"⚠️ {err[:60]}")
                self._tray.set_title("⚠️")
                gen = self._pill(PillState.ERROR, title=err[:60], sub=self._t("pill.error"))
                self._pill_hide_later(4.0, gen)
                return
            if not text:
                self._tray.set_status(self._t("st.silence"))
                self._tray.set_title(self._idle_title())
                self._pill_idle()
                return

            # Archive the (audio, text) pair BEFORE enhancing: the dataset must
            # hold what was actually spoken, not the LLM's rewrite of it — a
            # voice model trained on mismatched text learns to mispronounce.
            self._save_dataset_pair(text, lang)

            original_text = text
            text = self._maybe_enhance(text, lang)

            if self._cancel_req:  # Esc during the enhance step
                self._cancel_req = False
                self._tray.set_title(self._idle_title())
                self._busy = False
                self._begin_cancel_window(wav)
                return

            target = getattr(self, "_paste_target", None)
            pasted = self._deliver(text, target)
            self._log_dictation(text, original_text, target, lang, pasted, "batch")
            preview = text[:40] + ("…" if len(text) > 40 else "")
            if pasted:
                # Name the app the text landed in — AX can deliver to a window in
                # the background (Spotlight in front), so "✓" alone leaves the user
                # hunting for where it went.
                app_name = target.get("name", "?") if isinstance(target, dict) else "?"
                self._tray.set_status(self._t("st.okIn", app=app_name, dur=dur, preview=preview))
            else:
                # Couldn't deliver to the field — the text is on the clipboard.
                # The menu status line is invisible until the menu is opened, so
                # raise a real notification too.
                # (the pill's "Not inserted" toast with buttons is the visible
                # surface now — _deliver shows it, so no second notification.)
                self._tray.set_status(self._t("st.inBuffer", preview=preview))
            self._tray.set_title(self._idle_title())
        finally:
            self._busy = False

    # ── Streaming dictation ───────────────────────────────────────────────────
    def _start_streaming(self) -> None:
        """Begin a streaming session: spin up a single serialized worker that
        transcribes each segment and types it, in order, then start the recorder
        in segment mode. Segments queue up; the worker drains them one at a time
        so whisper is never hit concurrently (8 GB) and word order is preserved."""
        self._seg_queue = queue.Queue()
        self._first_typed = False
        self._stream_err = None
        self._typed_chars = 0
        # Sentences captured while no field was focused (Spotlight, desktop, an
        # app with no text box). Held here and handed over on the clipboard in one
        # piece at stop — never typed blind into the wrong place.
        self._buffered: list[str] = []
        # Latched once the input field is lost (or was never there): from that
        # point on every sentence goes to the buffer for the rest of the session,
        # even if a field reappears — we can't trust where live typing would land.
        self._buffer_mode = False
        # Latched the first time a segment fails to transcribe (server down), so
        # we fire exactly one notification instead of one per failed segment.
        # Cleared again as soon as a segment succeeds (server recovered).
        self._server_down = False
        # Rolling tail of what we've already transcribed this take, fed to whisper
        # as context on the next segment so it keeps continuity across cuts (far
        # fewer reformulated/invented words on short fragments).
        self._ctx_tail = ""
        # Everything recognized this take, untruncated — _ctx_tail is capped for
        # the prompt and can't stand in as the dataset transcript.
        self._take_text: list[str] = []
        self._seg_worker = threading.Thread(target=self._seg_worker_loop, daemon=True)
        self._seg_worker.start()
        self._recorder.start(on_segment=self._enqueue_segment, on_error=self._on_mic_error)

    def _enqueue_segment(self, seg_wav: bytes) -> None:
        """Recorder thread → worker queue. A None sentinel (from stop) ends the worker."""
        if self._seg_queue is not None:
            self._seg_queue.put(seg_wav)

    # Whisper keeps ~224 prompt tokens. Reserve the tail of that for rolling
    # context (~last spoken sentence) so the vocabulary prompt still fits in front.
    _CTX_TAIL_CHARS = 180

    # Meeting-stream liveness watchdog (regression 23.07.2026): a mute/unmute
    # cycle silently killed the SCK stream without a didStop callback, leaving the
    # transcriber mute while the UI showed "on". Instead of killing the whole
    # session on any capture stop, we restart only the capture stream (file /
    # worker / queue / tails preserved) and a heartbeat watchdog catches silent
    # stalls where no error ever fires.
    _MEETING_STALL_SEC = 8.0  # no audio buffer for this long ⇒ suspect a stall
    # A capture that never delivers its FIRST buffer is just as dead, and the
    # heartbeat can't see it (seconds_since_audio() reads None until buffer #1).
    # That blind spot is what left the menu offering "Stop transcription" for a
    # capture that had silently died — the zombie was invisible to the watchdog
    # after a recover started a stream that never came up (bug 07.08.2026).
    # Generous vs _MEETING_STALL_SEC: SCK setup is async (shareable content →
    # stream → start) and can take seconds on a loaded machine.
    _MEETING_FIRST_BUFFER_SEC = 15.0
    # Arrival is not sound (GoIT webinar, 26.08.2026). The system tap detached on
    # a foreground-app switch and delivered 50 minutes of exact digital zeros:
    # buffers kept coming, so _MEETING_STALL_SEC could never trip, SCK reported a
    # healthy stream, and the raw dump saved the silence as faithfully as it would
    # have saved the meeting. A run of digital zeros this long is treated as a
    # detached tap. Deliberately generous, because a quiet meeting looks identical
    # from here — nothing playing also yields exact zeros — and that false
    # positive is cheap: a restart inside real silence loses a sub-second of
    # nothing, while the false negative loses the recording.
    _MEETING_MUTE_SEC = 90.0
    # Middle rung: the tap is silent AND the output device has its IO open, so
    # something is holding the speakers. Weaker evidence than it sounds — a
    # conferencing app keeps that flag on through every pause (measured
    # 26.08.2026) — so this is not "8 seconds and restart". 45 s of unbroken
    # digital zeros while a call is open is not a pause any speaker takes.
    _MEETING_DEAF_SEC = 45.0
    # End-of-meeting verdict: one unbroken silent block at least this long in
    # the recovery file gets said out loud, whatever the transcript looks like.
    _MEETING_SILENT_GAP_WARN_SEC = 120.0
    # If the silence really is just silence, back off instead of restarting the
    # stream every 90 s all meeting: double per consecutive mute-recover, capped.
    # Reset the moment a buffer carries sound again.
    _MEETING_MUTE_BACKOFF_MAX = 900.0
    _MEETING_WATCHDOG_TICK = 3.0  # heartbeat check interval
    _MEETING_RECOVER_MAX = 3  # max restarts within the window below
    _MEETING_RECOVER_WINDOW = 30.0  # sliding window for the restart cap

    def _seg_worker_loop(self) -> None:
        # Vocabulary prompt is composed once — the active profile group doesn't
        # change mid-dictation. With no profile for this language, fall back to a
        # neutral language seed so the decoder keeps the right script (uk vs ru).
        lang = MODES.get(self._mode, MODES[DEFAULT_MODE])["language"]
        active = self._settings["active_profiles"].get(lang, [])
        base = compose_prompt(self._settings["profiles"], active, lang) or LANG_SEED.get(lang, "")
        self._base_prompt = base
        while True:
            item = self._seg_queue.get()
            if item is None:  # sentinel: stop() has queued the final segment already
                break
            self._process_segment(item, base)

    def _stream_prompt(self, base: str) -> str:
        """Per-segment whisper prompt: the vocabulary/seed base, then the rolling
        tail of what was already said this take. Base goes first and the recent
        context last — whisper keeps the END of an over-long prompt, so the
        nearest context survives truncation."""
        # In auto mode, rolling tail can prime the decoder and cause cross-language
        # translation bleed; skip tail to keep language detection fresh.
        if MODES.get(self._mode, {}).get("language") == "auto":
            return base.strip()
        tail = self._ctx_tail[-self._CTX_TAIL_CHARS :]
        return f"{base} {tail}".strip() if base or tail else ""

    def _process_segment(self, seg_wav: bytes, prompt: str) -> None:
        """Transcribe one segment and deliver it. If a text field is focused, type
        it live; if the field is gone (Spotlight, desktop, no text box) hold it on
        the clipboard instead of typing blind into the wrong place. A failed
        segment is logged and skipped — the session stays alive."""
        text, err = transcribe(seg_wav, mode=self._mode, prompt=self._stream_prompt(prompt))
        if self._cancel_req:  # Esc: this segment is dropped, nothing gets typed
            return
        if err:
            # The server is unreachable mid-take. Surface it *now* — not only at
            # Stop — with a red HUD state and a single push, so the user isn't
            # left talking to a dead server thinking it's still listening. The
            # full clip is still saved (if enabled) for re-transcription.
            self._stream_err = err
            self._tray.set_status(f"⚠️ {err[:60]}")
            if not self._server_down:
                self._server_down = True
                self._tray.notify(
                    "Pysar",
                    self._t("notif.serverDownTitle"),
                    self._t("notif.serverDownMsg"),
                )
            self._tray.show_hud(self._t("hud.serverDown"), "error")
            return
        if not text:
            self._tray.show_hud(self._t("hud.listening"), "listening")
            return
        # A segment came back → the server is alive again; re-arm the notice.
        self._server_down = False
        # Extend the rolling context with what was just recognized (typed or
        # buffered alike — continuity is about the words, not where they landed).
        self._ctx_tail = f"{self._ctx_tail} {text}".strip()[-self._CTX_TAIL_CHARS :]
        self._take_text.append(text)

        if self._onboarding_take(text):
            self._first_typed = True
            return
        target = getattr(self, "_paste_target", None)
        if self._buffer_mode or not self._paster.has_editable_focus(target):
            # No field to type into → latch buffer mode for the rest of the
            # session and accumulate this sentence. We don't write the clipboard
            # per sentence (that would clobber it mid-dictation and surprise the
            # user); the whole buffer is placed on the clipboard once, at stop.
            # Don't touch _first_typed: the live-typing space logic stays about
            # what actually went into the field, independent of buffered text.
            if not self._buffer_mode:
                self._buffer_mode = True
                # One-time push so the user knows live typing has stopped and the
                # rest is being collected for a single ⌘V after Stop.
                self._tray.notify(
                    "Pysar",
                    self._t("notif.bufferModeTitle"),
                    self._t("notif.bufferModeMsg"),
                )
            self._buffered.append(text)
            self._tray.set_status(self._t("st.buffering", n=len(self._buffered)))
            self._pill(PillState.BUFFERING, n=len(self._buffered), progress=None,
                       live=" ".join(self._buffered))
            return

        # First inserted chunk has no leading space; later ones join with one
        # (whisper supplies in-sentence punctuation).
        chunk = text if not self._first_typed else " " + text
        self._paster.type_text(chunk)
        self._first_typed = True
        self._typed_chars += len(chunk)
        preview = text[:40] + ("…" if len(text) > 40 else "")
        self._tray.set_status(self._t("st.streaming", preview=preview))
        self._pill(PillState.LISTENING, live=" ".join(self._take_text))

    def _on_mic_error(self, msg: str) -> None:
        self._stream_err = msg
        self._tray.set_status(self._t("st.micError"))
        self._tray.set_state(TrayKind.ERROR, ERR_MIC)
        self._tray.notify("Pysar", self._t("notif.micErrorTitle"), self._t("notif.micErrorMsg"))

    def _finish_streaming(self) -> None:
        try:
            wav = self._recorder.stop()  # flushes the final segment through _enqueue_segment
            self._cue("stop")

            # Persist the full clip for recoverability, as in batch mode.
            if wav is not None and self._settings["save_recordings"]:
                try:
                    save_recording(wav, self._settings["keep_last"])
                except Exception as e:
                    print(f"⚠️ save_recording failed: {e}")

            # No more segments coming → tell the worker to finish, then wait for it
            # to drain the queue so the last sentence is typed before we go idle.
            if self._seg_queue is not None:
                self._seg_queue.put(None)
            if self._seg_worker is not None:
                self._seg_worker.join(timeout=60)

            # The take's full transcript only exists once the worker has drained,
            # so the dataset pair is written here rather than per segment.
            lang = MODES.get(self._mode, MODES[DEFAULT_MODE])["language"]
            self._save_dataset_pair(" ".join(self._take_text), lang)

            # Sentences captured while no field was focused stay on the clipboard;
            # tell the user with a visible notification so the away-portion isn't
            # forgotten (the menu status line is invisible until the menu opens).
            buffered = getattr(self, "_buffered", [])
            full_text = " ".join(self._take_text)
            app_name = (
                self._paste_target.get("name", "?")
                if isinstance(getattr(self, "_paste_target", None), dict)
                else "?"
            )
            self._tray.disarm_escape()
            self._log_dictation(
                full_text, "", getattr(self, "_paste_target", None), lang,
                bool(self._first_typed and not buffered), "streaming",
            )
            if buffered:
                self._paster.set_clipboard(" ".join(buffered))
                self._last.set(full_text, app_name, inserted=False)
                self._pill(PillState.CLIPBOARD, preview=" ".join(buffered).replace("\n", " ")[:120])
                self._pill_hide_later(15.0, self._pill_gen)
            elif self._first_typed:
                self._last.set(full_text, app_name, inserted=True)
                gen = self._pill(PillState.INSERTED, app=app_name)
                self._pill_hide_later(INSERTED_PILL_SEC, gen)
            else:
                self._pill_idle()

            if self._first_typed:
                app_name = (
                    self._paste_target.get("name", "?")
                    if isinstance(getattr(self, "_paste_target", None), dict)
                    else "?"
                )
                self._tray.set_status(self._t("st.streamDone", app=app_name, n=self._typed_chars))
            elif buffered:
                self._tray.set_status(self._t("st.bufferDone", n=len(buffered)))
            elif self._stream_err:
                self._tray.set_status(f"⚠️ {self._stream_err[:60]}")
            else:
                self._tray.set_status(self._t("st.silence"))
            self._tray.set_title(self._idle_title())
        finally:
            self._busy = False

    # ── Transcribe everything (system audio + mic → transcript) ───────────────
    def _on_toggle_meeting(self) -> None:
        """Menu toggle. Start/stop a system-audio + mic capture into the live
        transcript window. Independent of the dictation hotkey."""
        # A stop already in flight owns the toggle: without this the click fell
        # through to the start branch (_meeting is False the moment stopping
        # begins), _start_meeting bounced it into the menu-only status line, and
        # the user saw a dead button (report 07.08.2026).
        if self._meeting_stopping:
            self._tray.set_status(self._t("st.meetingStopping"))
            self._tray.show_hud(self._t("hud.meetingStopping"), "recognizing")
            threading.Timer(2.0, self._tray.hide_hud).start()
            return
        if self._meeting:
            threading.Thread(target=self._stop_meeting, daemon=True).start()
        else:
            self._start_meeting()

    def _on_island_stop(self) -> None:
        """The island's own Stop button. Same path as the menu item — the button
        exists because the menu item can be invisible on a crowded menu bar (it
        gets pushed under the notch), which left a running capture with no
        reachable off switch (17.08.2026)."""
        if self._meeting and not self._meeting_stopping:
            threading.Thread(target=self._stop_meeting, daemon=True).start()

    def _start_meeting(self) -> None:
        # Starting a capture mid-dictation stays blocked (finish the sentence
        # first); the reverse — dictating while a capture runs — is allowed when
        # the capture doesn't hold the mic (see _on_toggle). Whisper requests
        # from the two paths are serialized in transcriber.py.
        if self._recording or self._busy:
            self._tray.set_status(self._t("st.transcribing"))
            return
        if self._meeting_stopping:
            # The previous capture is still draining its queue (can take up to
            # a minute); starting a second one on top would race the worker and
            # desync the menu state (stress test 08.07.2026, bug 1).
            self._tray.set_status(self._t("st.meetingStopping"))
            return
        self._meeting = True
        self._meeting_tails = {}
        self._meeting_server_down = False
        self._warm_whisper()

        spk_labels = {"sys": self._t("transcript.spk.sys"), "mic": self._t("transcript.spk.mic")}
        if self._transcript_window is None:
            self._transcript_window = TranscriptWindow(
                self._t("transcript.title"),
                on_frame_change=self._on_island_frame_change,
                on_stop=self._on_island_stop,
            )
        self._transcript_window.set_source_labels(spk_labels)
        self._transcript_window.set_on_open_text(
            lambda p: getattr(self._tray, "open_history", lambda _p: None)(p)
        )
        # Re-pushed each start: the window outlives a language switch.
        self._transcript_window.set_stop_labels(
            self._t("transcript.stop"), self._t("transcript.stopping")
        )
        self._wire_island(self._transcript_window)
        self._transcript_window.clear()
        self._transcript_window.apply_theme(self._settings.get("ui_theme", "auto"))
        self._transcript_window.set_on_top(self._settings.get("meeting_on_top", True))
        self._transcript_window.set_frame(self._settings.get("meeting_island_frame"))
        self._transcript_window.set_opacity(self._settings.get("meeting_island_opacity", 0.92))
        # "Record without the window" — keep the .md autosave, skip the island.
        hidden = self._settings.get("meeting_hidden", False)
        if not hidden:
            self._transcript_window.show(self._t("transcript.title"))
        elif not self._settings.get("meeting_save_file", True):
            # Hidden AND not saving → nothing would be captured anywhere; warn.
            self._tray.notify(
                "Pysar", self._t("notif.hiddenNoSaveTitle"), self._t("notif.hiddenNoSaveMsg")
            )
        if self._settings.get("meeting_save_file", True):
            self._transcript_file = TranscriptFile()
            self._transcript_file.set_source_labels(spk_labels)
            try:
                _md = self._transcript_file.open()
                with contextlib.suppress(Exception):
                    from .history import mark_live

                    mark_live(Path(_md or self._transcript_file.path))
            except Exception as e:
                print(f"⚠️ transcript file open failed: {e}")
                self._transcript_file = None
        else:
            self._transcript_file = None

        # Single serialized worker drains segments one at a time (whisper is never
        # hit concurrently), mirroring the streaming dictation path.
        self._meeting_queue = queue.Queue()
        self._meeting_worker = threading.Thread(target=self._meeting_worker_loop, daemon=True)
        self._meeting_worker.start()

        capture_mic = self._settings.get("meeting_capture_mic", True)
        self._meeting_mic = bool(capture_mic)
        source_mode = self._settings.get("meeting_source_mode", "off")
        # One recovery stem per meeting; the recorder suffixes it if a recover
        # restarts capture mid-session, so nothing already saved gets truncated.
        self._meeting_stem = time.strftime("%Y-%m-%d_%H-%M-%S")
        mic_uid = _mic_uid_for_name(self._settings.get("mic"))
        mic_aec = bool(self._settings.get("meeting_mic_aec", False))
        self._warn_if_mic_not_pinned(capture_mic, None if mic_aec else mic_uid)
        # 🔴 Before 24.08.2026 the recorder was built without either of these:
        # the chosen mic never reached SCK, and audio never reached the disk.
        self._meeting_cue("meeting_start", wait=True)  # before the capture opens
        self._sysrec = SystemAudioRecorder(
            capture_mic=capture_mic,
            source_mode=source_mode,
            raw_dump_dir=meetings_dir(),
            raw_dump_stem=self._meeting_stem,
            mic_device_uid=mic_uid,
            mic_aec=mic_aec,
        )
        self._sysrec.start(on_segment=self._enqueue_meeting, on_error=self._on_meeting_error)
        # Baseline for the output-switch check. Taken here, not in the watchdog:
        # the watchdog must compare against the device this capture was BUILT on.
        self._capture_output_device = default_output_device()
        self._mute_recover_streak = 0

        self._tray.set_meeting_active(True)
        self._tray.set_title("🎧")
        # Name what is actually being captured — with the mic off, "system audio
        # + mic" is a lie the user reads right after flipping the switch.
        self._tray.set_status(self._t("st.meetingOn" if capture_mic else "st.meetingOnSys"))

        # Liveness watchdog: catches a silent SCK stall (mute/unmute) that fires no
        # error and would otherwise leave the transcriber mute until a manual restart.
        self._watchdog_stop.clear()
        self._meeting_recover_count = 0
        self._meeting_recover_window_start = time.monotonic()
        self._capture_started_at = time.monotonic()  # first-buffer deadline runs from here
        self._watchdog_thread = threading.Thread(target=self._meeting_watchdog_loop, daemon=True)
        self._watchdog_thread.start()

    def _warn_if_mic_not_pinned(self, capture_mic: bool, mic_uid: str | None) -> bool:
        """Say out loud when the meeting will NOT record the mic that was chosen.

        A capture that cannot pin the device falls back to the system default —
        on this Mac that means the AirPods link (the phone call itself) instead
        of the built-in mic, which is exactly how the 24.08.2026 recording turned
        out useless. Silence here is the expensive option: the user finds out
        only once the conversation is over. Returns True when it warned."""
        name = self._settings.get("mic")
        if not capture_mic or not name:
            return False  # system default was the explicit choice — nothing to pin
        if mic_uid and mic_pinning_supported():
            return False
        # 🔴 12.09.2026. З апаратним AEC мік закріпити НЕМА чим: VPIO слухає
        # системний вхід, тому вибір у меню тут — обіцянка, якої шлях не тримає.
        # Краще сказати те саме попередження, ніж дати людині думати, що пишемо
        # вбудований мікрофон, поки насправді пишемо AirPods.
        with contextlib.suppress(Exception):
            self._tray.notify(
                "Pysar",
                self._t("notif.micPinFailedTitle"),
                self._t("notif.micPinFailedMsg", name=name),
            )
        return True

    def _enqueue_meeting(
        self, seg_wav: bytes, source: str | None = None, span: tuple[float, float] | None = None
    ) -> None:
        # span = (t0, t1) у секундах від початку захоплення, з лічильника семплів
        # у сирому дампі. Їде через чергу разом зі звуком, бо на виході воркера
        # реальний час уже не відновити — там лише годинник (фіча 06.09.2026).
        if self._meeting_queue is not None:
            self._meeting_queue.put((seg_wav, source, span))

    def _on_meeting_error(self, msg: str) -> None:
        """Capture reported an error or an unrequested stop. Before 23.07.2026 this
        unconditionally killed the meeting — a mute/unmute cycle destroyed the whole
        session. Now, while the meeting is still meant to be running, we restart only
        the capture stream (session preserved); a burst of repeated failures falls
        back to full teardown inside _recover_meeting_capture. Runs on the SCK
        delegate thread, so hand recovery off to a worker thread and return fast."""
        print(f"⚠️ system capture: {msg}")
        if self._meeting and not self._meeting_stopping:
            threading.Thread(target=self._recover_meeting_capture, args=(msg,), daemon=True).start()

    def _meeting_watchdog_loop(self) -> None:
        """Detect a silent stream stall — SCK stops delivering buffers but never
        fires didStop (the mute/unmute deadlock). While the meeting runs, if no
        audio buffer has arrived for _MEETING_STALL_SEC, restart the capture."""
        while not self._watchdog_stop.wait(self._MEETING_WATCHDOG_TICK):
            self._watchdog_tick()

    def _watchdog_tick(self) -> str | None:
        """One liveness check. Returns the recover reason it acted on (None when
        the capture looks alive), so the rule is testable without the thread."""
        if not self._meeting or self._meeting_stopping:
            return None
        sysrec = self._sysrec  # atomic snapshot
        if sysrec is None:
            return None
        # Output switched under a live capture — AirPods pulled out and sound
        # back on the speakers, a headset connecting mid-call. Checked BEFORE the
        # heartbeats and acted on immediately: the tap can survive the switch
        # attached to the device that just left, and every second spent proving
        # that by silence is a second of the meeting on the floor. A restart here
        # costs well under a second, so we do not wait to be sure.
        device = default_output_device()
        if (
            device is not None
            and self._capture_output_device is not None
            and device != self._capture_output_device
        ):
            self._capture_output_device = device
            reason = "watchdog: output device changed"
            self._recover_meeting_capture(reason)
            return reason
        dt = sysrec.seconds_since_audio()
        if dt is None:
            # No buffer has EVER arrived on this stream. Warmup for the first
            # seconds, dead-on-arrival after that — treat it as a stall, or the
            # watchdog stays blind forever and the meeting becomes a zombie.
            waited = time.monotonic() - self._capture_started_at
            if not self._capture_started_at or waited <= self._MEETING_FIRST_BUFFER_SEC:
                return None
            reason = f"watchdog: no first buffer in {waited:.0f}s"
        elif dt > self._MEETING_STALL_SEC:
            reason = f"watchdog: no audio {dt:.0f}s"
        else:
            # Buffers are arriving. That only proves the stream is plumbed, not
            # that it is hearing anything — check the sound heartbeat too.
            mute = sysrec.seconds_since_sound()
            if mute is None:
                return None
            if mute < self._MEETING_STALL_SEC and sysrec.heard_sound():
                self._mute_recover_streak = 0
                return None
            base = self._MEETING_MUTE_SEC
            if output_is_running(device):
                # Someone is holding the speakers open while we hear nothing.
                base = self._MEETING_DEAF_SEC
            limit = min(base * (2**self._mute_recover_streak), self._MEETING_MUTE_BACKOFF_MAX)
            if mute <= limit:
                return None
            self._mute_recover_streak += 1
            reason = f"watchdog: system tap silent {mute:.0f}s"
        self._recover_meeting_capture(reason)
        return reason

    _DISPLAY_WAIT_MAX_SEC = 3600.0  # довша за будь-яку зустріч пауза — не вічний цикл

    def _wait_for_display(self) -> bool:
        """Дочекатись екрана перед перезапуском захоплення.

        Повертає False, якщо чекати вже нема для кого: людина натиснула «Стоп»
        або екран не повернувся за годину. Лічильник відновлень при поверненні
        екрана скидається — інцидент «кришку закрили й відкрили» не має тягнути
        за собою штрафні бали з попереднього."""
        if displays_present():
            return True
        print("⏸ екрана нема (кришка/сон) — чекаю, не витрачаю спроби")
        waited = 0.0
        while waited < self._DISPLAY_WAIT_MAX_SEC:
            if not self._meeting or self._meeting_stopping:
                return False
            time.sleep(1.0)
            waited += 1.0
            if displays_present():
                self._meeting_recover_count = 0
                self._meeting_recover_window_start = time.monotonic()
                print(f"▶️ екран повернувся через {waited:.0f} с — піднімаю захоплення")
                return True
        return False

    def _recover_meeting_capture(self, reason: str) -> None:
        """Restart only the SCK capture stream, keeping the live meeting session
        (file, worker, queue, per-source tails) intact. Serialised by
        _recover_lock so the watchdog and _on_meeting_error can't recover twice at
        once; a no-op once the user has begun stopping. If more than
        _MEETING_RECOVER_MAX restarts happen inside _MEETING_RECOVER_WINDOW the
        stream is deemed unrecoverable (e.g. Screen Recording revoked) and we fall
        back to a clean _stop_meeting — the transcript file is complete up to here."""
        with self._recover_lock:
            if not self._meeting or self._meeting_stopping:
                return

            now = time.monotonic()
            if (
                self._meeting_recover_count == 0
                or now - self._meeting_recover_window_start > self._MEETING_RECOVER_WINDOW
            ):
                self._meeting_recover_count = 0
                self._meeting_recover_window_start = now
            # 🔴 12.09.2026. Закрита кришка (або сон екрана) валить потік з
            # -3815: екрана нема — чіплятись нема до чого. Раніше це коштувало
            # зустрічі: три миттєві невдалі рестарти за 30 с вибирали ліміт, і
            # Писар глушив СЕСІЮ — хоч варто було просто дочекатись, поки екран
            # повернеться. Зустріч не переписати, тому тут чекаємо, а не рахуємо
            # штрафні: без екрана жодна спроба все одно не злетить.
            if not self._wait_for_display():
                return

            self._meeting_recover_count += 1

            if self._meeting_recover_count > self._MEETING_RECOVER_MAX:
                print(f"⚠️ meeting capture unrecoverable ({reason}) — stopping")
                self._tray.notify(
                    "Pysar", self._t("notif.captureLostTitle"), self._t("notif.captureLostMsg")
                )
                self._tray.show_hud(self._t("hud.captureLost"), "error")
                threading.Timer(3.0, self._tray.hide_hud).start()
                self._stop_meeting()
                return

            print(f"🔁 meeting capture recover ({reason})")
            # A capture that dies MID-call has to leave a trace that outlives the
            # 2-second HUD below: the user is on the phone, not watching the menu
            # bar, and would otherwise learn about the gap only from a transcript
            # that simply stops. So: a system notification (stays in Notification
            # Centre) plus a line in the transcript itself, marking the spot.
            # Once per recover window, not per restart — a flapping stream must
            # not turn into a stack of notifications (the counter is reset above
            # when _MEETING_RECOVER_WINDOW has elapsed, so a genuinely new
            # incident later does speak up again).
            if self._meeting_recover_count == 1:
                with contextlib.suppress(Exception):
                    self._tray.notify(
                        "Pysar",
                        self._t("notif.captureRestartTitle"),
                        self._t("notif.captureRestartMsg"),
                    )
                if self._transcript_file is not None:
                    with contextlib.suppress(Exception):
                        self._transcript_file.append(self._t("transcript.captureRestart"))
            # Tear down the dead recorder and start a FRESH one — reusing the dead
            # object risks leftover stream refs holding the mic. Same callbacks keep
            # the worker/queue/file/tails wired unchanged.
            if self._sysrec is not None:
                with contextlib.suppress(Exception):
                    self._sysrec.stop()
            capture_mic = self._settings.get("meeting_capture_mic", True)
            source_mode = self._settings.get("meeting_source_mode", "off")
            self._sysrec = SystemAudioRecorder(
                capture_mic=capture_mic,
                source_mode=source_mode,
                raw_dump_dir=meetings_dir(),
                raw_dump_stem=getattr(self, "_meeting_stem", "") or "",
                mic_device_uid=_mic_uid_for_name(self._settings.get("mic")),
                mic_aec=bool(self._settings.get("meeting_mic_aec", False)),
            )
            self._sysrec.start(on_segment=self._enqueue_meeting, on_error=self._on_meeting_error)
            # The fresh stream is built on whatever device is current NOW — rebase,
            # or a switch we just recovered from keeps firing forever.
            self._capture_output_device = default_output_device()
            # Re-arm the first-buffer deadline: if THIS stream never comes up the
            # watchdog must notice (it reads None until buffer #1) instead of
            # going quiet for the rest of the meeting.
            self._capture_started_at = time.monotonic()
            # A single tray update, not a notification per restart — no spam.
            self._tray.set_status(self._t("st.meetingRecovering"))
            # With the transcript island hidden the menu status line is the only
            # channel, and it's invisible until the menu is opened — show the HUD
            # so a recovering capture isn't silent.
            self._tray.show_hud(self._t("hud.meetingRecovering"), "error")
            threading.Timer(2.0, self._tray.hide_hud).start()

    def _meeting_worker_loop(self) -> None:
        # Meeting language is its own setting; None / unknown falls back to the live
        # dictation mode. Resolved once per capture so it's stable for the session.
        mode = self._settings.get("meeting_mode") or self._mode
        if mode not in MODES:
            mode = self._mode
        lang = MODES.get(mode, MODES[DEFAULT_MODE])["language"]
        # Source switch: "custom" uses the context-hint field (falling back to
        # profiles only when it's empty); "profiles" always uses the active speech
        # profiles for the meeting language.
        source = self._settings.get("meeting_prompt_source", "custom")
        custom = (self._settings.get("meeting_prompt") or "").strip()
        if source == "custom" and custom:
            base = custom
        else:
            active = self._settings["active_profiles"].get(lang, [])
            base = compose_prompt(self._settings["profiles"], active, lang) or LANG_SEED.get(
                lang, ""
            )
        # Per-meeting hallucination/echo filter (see meetingfilter.py). Lives for
        # one capture: language votes and the echo window must not leak between
        # meetings.
        mfilter = MeetingFilter(auto_lang=(lang == "auto"))
        while True:
            item = self._meeting_queue.get()
            if item is None:  # sentinel queued by _stop_meeting
                break
            seg_wav, source, span = item
            self._process_meeting_segment(seg_wav, source, base, mode, mfilter, span)

    def _process_meeting_segment(
        self,
        seg_wav: bytes,
        source: str | None,
        base: str,
        mode: str,
        mfilter: MeetingFilter,
        span: tuple[float, float] | None = None,
    ) -> None:
        # When the mic is off the whole stream is system audio, so label it
        # "System" even in the mixed ("off") mode where syscap can't tag a source.
        if source is None and not self._settings.get("meeting_capture_mic", True):
            source = "sys"
        # In auto mode, rolling tail primes decoder and causes cross-language
        # bleed; use only base to keep language detection fresh. Otherwise feed
        # this source's own rolling tail (keeping each speaker's context separate).
        if MODES.get(mode, {}).get("language") == "auto":
            prompt = base.strip()
        else:
            tail = self._meeting_tails.get(source, "")[-self._CTX_TAIL_CHARS :]
            prompt = f"{base} {tail}".strip() if (base or tail) else ""
        text, meta, err = transcribe_meeting(seg_wav, mode=mode, prompt=prompt)
        if err:
            if not self._meeting_server_down:
                self._meeting_server_down = True
                self._tray.notify(
                    "Pysar", self._t("notif.serverDownTitle"), self._t("notif.serverDownMsg")
                )
            self._tray.set_status(f"⚠️ {err[:60]}")
            return
        if not text:
            return
        self._meeting_server_down = False
        # review() also TRIMS: when only part of a mic block is echo of the
        # system channel, the echo segments go and her own words stay (12.09).
        text, parts, drop = mfilter.review(text, source, meta)
        if drop is not None:
            # Dropped lines also stay out of the rolling tail: a mic-bleed echo
            # would otherwise prime this channel's decoder with the other
            # speaker's words.
            print(f"🧹 meeting filter [{drop}]: {text[:80]}")
            return
        ts = datetime.now()  # stamp at transcription time = when the line was said
        prev = self._meeting_tails.get(source, "")
        self._meeting_tails[source] = f"{prev} {text}".strip()[-self._CTX_TAIL_CHARS :]
        if self._transcript_window is not None:
            self._transcript_window.append(text, source, ts)
        if self._transcript_file is not None:
            with contextlib.suppress(Exception):
                self._transcript_file.append(text, source, ts, span, parts)
        preview = text[:40] + ("…" if len(text) > 40 else "")
        self._tray.set_status(self._t("st.meetingLine", preview=preview))

    def _wire_island(self, win) -> None:
        """Hand the island its captions and live providers (re-pushed per start:
        the window outlives a language switch)."""
        keys = (
            "text copyAll copied onTop opacity compact collapse meterSys meterMic jump "
            "silent draining progressMin progressSeg wrapping done voices voices1 "
            "openText copy reveal close durMin"
        ).split()
        win.set_strings({k: self._t(f"transcript.{k}") for k in keys})
        win.set_status_provider(self._island_status)
        win.set_on_top_change(self._on_set_meeting_on_top)
        win.set_on_opacity_change(self._on_set_meeting_opacity)
        win.set_on_marks_change(self._on_island_marks)
        with contextlib.suppress(Exception):
            self._tray.set_levels_provider(self._tray_levels)

    def _island_status(self):
        """(sys_level, mic_level, silent_seconds|None) — cheap reads, polled ~10x/s."""
        rec = self._sysrec
        if rec is None:
            return 0.0, 0.0, None
        lv = rec.levels()
        return lv.get("sys", 0.0), lv.get("mic", 0.0), rec.seconds_since_sound()

    def _tray_levels(self):
        rec = self._sysrec
        return rec.levels() if (rec is not None and self._meeting) else None

    def _on_set_meeting_on_top(self, on: bool) -> None:
        with contextlib.suppress(Exception):
            self._settings["meeting_on_top"] = bool(on)
            save_settings(self._settings)

    def _on_island_marks(self, marks: list) -> None:
        """Write the «important» lines next to the transcript: <stem>.важливе.md.
        Only clock + label + the line text (already in the transcript)."""
        tf = self._transcript_file
        path = tf.path if tf is not None else getattr(self, "_last_transcript_path", None)
        if not path:
            return
        with contextlib.suppress(Exception):
            out = Path(str(Path(path).with_suffix("")) + ".важливе.md")
            if not marks:
                if out.exists():
                    out.write_text("", encoding="utf-8")
                return
            lines = [f"# {self._t('transcript.important')}\n"]
            for m in marks:
                lines.append(f"**{m.get('label') or ''} · {m.get('clock') or ''}**\n\n{m.get('text') or ''}\n")
            out.write_text("\n".join(lines), encoding="utf-8")

    @staticmethod
    def _queued_minutes(q) -> tuple[float, int]:
        """(minutes of audio, clip count) still waiting in the meeting queue."""
        mins, n = 0.0, 0
        if q is None:
            return mins, n
        with contextlib.suppress(Exception):
            with q.mutex:
                items = list(q.queue)
            for it in items:
                if it is None:
                    continue
                n += 1
                span = it[2] if len(it) > 2 else None
                if span:
                    mins += max(0.0, float(span[1]) - float(span[0])) / 60.0
        return mins, n

    @staticmethod
    def _count_voices(path) -> int | None:
        """Number of distinct speakers in a diarized transcript (headings only)."""
        import re

        try:
            txt = Path(path).read_text(encoding="utf-8")
        except Exception:
            return None
        names = set(re.findall(r"^\*\*(.+?) · [^*]*\*\*\s*$", txt, flags=re.M))
        return len(names) or None

    _MEETING_DRAIN_TIMEOUT = 60.0  # hard ceiling on how long a stop may block

    def _await_drain(self) -> None:
        """Wait for the worker to transcribe what was already said, counting down
        out loud.

        A stop is never instant — the audio captured before the click still has to
        go through whisper, and on the CPU fallback that runs close to a minute.
        The old code joined for 60 s in complete silence, so the menu sat on
        "⏳ Stopping…" with nothing moving and read as a hang (18.08.2026). Now the
        status line names how much is left, so a slow stop looks slow rather than
        broken."""
        worker = self._meeting_worker
        if worker is None:
            return
        deadline = time.monotonic() + self._MEETING_DRAIN_TIMEOUT
        shown = None
        total_min, total_n = self._queued_minutes(self._meeting_queue)
        while worker.is_alive() and time.monotonic() < deadline:
            worker.join(timeout=0.4)
            q = self._meeting_queue
            # −1 for the sentinel that is sitting in the queue behind the audio.
            left = max((q.qsize() if q is not None else 0) - 1, 0)
            if left != shown:
                shown = left
                with contextlib.suppress(Exception):
                    self._tray.set_status(self._t("st.meetingDraining", n=left))
                win = self._transcript_window
                if win is not None and total_n:
                    with contextlib.suppress(Exception):
                        left_min, _ = self._queued_minutes(self._meeting_queue)
                        if total_min > 0:
                            win.set_progress(max(total_min - left_min, 0.0), total_min, "min")
                        else:
                            win.set_progress(max(total_n - left, 0), total_n, "seg")
        if worker.is_alive():
            # Leave it running (it owns the transcript file writes) but stop
            # holding the UI hostage: the menu goes back to a usable state.
            print(
                f"⚠️ meeting worker still busy after {self._MEETING_DRAIN_TIMEOUT:.0f}s "
                "— letting it finish in the background"
            )

    def _stop_meeting(self) -> None:
        # Flag flip + capture teardown under the recover lock: a recover that
        # already passed its own guard would otherwise start a FRESH stream behind
        # our back (orphan capture holding the mic, segments into a dead queue).
        # The lock is reentrant — the restart-cap path calls us from inside it.
        # Draining happens outside the lock: it can take up to a minute and must
        # not block the watchdog thread that long.
        with self._recover_lock:
            if not self._meeting:
                return
            self._meeting = False
            self._meeting_mic = False
            self._meeting_stopping = True  # _start_meeting refuses until the drain ends
            # Silence the watchdog before draining so it can't fire a spurious recover
            # while the queue flushes; the guards above (_meeting / _meeting_stopping)
            # also make _recover_meeting_capture a no-op from here on.
            self._watchdog_stop.set()
            # Say "stopping" in the MENU now, not after the drain. The label used to
            # flip only in the finally below, up to a minute later, so the item still
            # read "Stop transcription" and a click on it fell through to the start
            # branch and was swallowed — the user read that as a frozen button
            # (report 07.08.2026).
            with contextlib.suppress(Exception):
                self._tray.set_meeting_stopping()
                self._tray.set_status(self._t("st.meetingStopping"))
            # …and say it OUTSIDE the menu too. The menu closes the instant you
            # click, so a label that only changes inside it is feedback nobody
            # sees: the tester clicked stop, watched an unchanged island for the
            # length of the drain, and read it as "nothing happened"
            # (17.08.2026). The glyph, the HUD and the island caption all flip now.
            with contextlib.suppress(Exception):
                self._tray.set_title("⏳")
                self._tray.show_hud(self._t("hud.meetingStopping"), "recognizing")
            # Suppressed on purpose: this whole block runs BEFORE the try/finally
            # below, so anything that throws here escapes _stop_meeting with the
            # menu already switched to "⏳ Stopping…" and _meeting_stopping stuck
            # at True — a capture that can never be stopped OR restarted again.
            # Cosmetics must never be able to do that (18.08.2026).
            if self._transcript_window is not None:
                with contextlib.suppress(Exception):
                    self._transcript_window.set_stopping(True)
            # Stop capture (flushes the trailing segment into the queue) while still
            # holding the lock, so no recover can resurrect the stream after this.
            if self._sysrec is not None:
                with contextlib.suppress(Exception):
                    self._sysrec.stop()
        self._meeting_cue("meeting_stop")  # capture is already closed
        # How much audio actually reached the disk. 0.0 means the capture was mute
        # for the whole session — the failure that cost a one-off phone call on
        # 24.08.2026 and passed silently as an empty transcript.
        dump_secs, dump_paths, dump_gap = 0.0, [], 0.0
        if self._sysrec is not None:
            with contextlib.suppress(Exception):
                dump_secs = self._sysrec.dump_seconds()
                dump_paths = self._sysrec.dump_paths()
                dump_gap = self._sysrec.dump_silent_run_seconds()
        saved_path = None
        sidecar_path = None
        late = None  # (воркер, файл), якщо віспер ще дописує після таймауту
        try:
            # Drain the worker so the final sentence lands before the file is closed.
            if self._meeting_queue is not None:
                self._meeting_queue.put(None)
            self._await_drain()
            with contextlib.suppress(Exception):
                from .history import clear_live

                clear_live()  # запис скінчився — Історія більше не каже «Йде запис»

            if self._transcript_file is not None:
                saved_path = str(self._transcript_file.path or "")
                self._last_transcript_path = saved_path
                sidecar_path = self._transcript_file.segments_path
                worker = self._meeting_worker
                if worker is not None and worker.is_alive():
                    # 🔴 11.09.2026: раніше файл закривався тут же, і все, що віспер
                    # розпізнавав після 60-секундного таймауту, падало в
                    # `if self._transcript_file is not None` і НЕ записувалось.
                    # Зустріч не перезаписується — закриваємо у фоні, після воркера.
                    late = (worker, self._transcript_file)
                else:
                    self._transcript_file.close()
                    self._transcript_file = None
        finally:
            # The UI reset must land even if the drain/close above blew up —
            # otherwise the menu keeps offering "stop transcription" for a
            # capture that no longer exists (stress test 08.07.2026, bug 1).
            self._meeting_stopping = False
            # Join the watchdog (already signalled). Skip if we ARE the watchdog
            # thread — a cap-triggered recover calls _stop_meeting on that thread,
            # and joining self would raise; it exits on its own next tick.
            wd = self._watchdog_thread
            if wd is not None and wd is not threading.current_thread() and wd.is_alive():
                wd.join(timeout=self._MEETING_WATCHDOG_TICK + 1.0)
            # Every reset step is isolated: these used to run unguarded, so one
            # throw (a window torn down mid-stop, say) skipped everything after
            # it — including the menu reset, which then read "⏳ Stopping…"
            # forever while nothing was running (18.08.2026).
            with contextlib.suppress(Exception):
                self._tray.hide_hud()
            if self._transcript_window is not None:
                with contextlib.suppress(Exception):
                    if self._transcript_window.is_shown():
                        # Not hide(): the island turns into the «done» card
                        # (duration, voice count later, open/copy/reveal).
                        self._transcript_window.finish(dump_secs or None, None, saved_path or None)
                    else:
                        self._transcript_window.set_stopping(False)
            with contextlib.suppress(Exception):
                self._tray.set_meeting_active(False)
            with contextlib.suppress(Exception):
                self._tray.set_status(self._t("st.meetingOff"))
            with contextlib.suppress(Exception):
                self._tray.set_title(self._idle_title())
            # Report the recovery buffer BEFORE the ordinary "saved" notice: when
            # the capture was mute, "transcript saved" is the misleading half of
            # the truth and must not be the last thing the user reads.
            if dump_secs <= 0.0:
                print("‼️ meeting captured NO audio at all — nothing was recorded")
                with contextlib.suppress(Exception):
                    self._tray.notify(
                        "Pysar", self._t("notif.noAudioTitle"), self._t("notif.noAudioMsg")
                    )
            elif dump_paths:
                print(f"💾 raw audio kept ({dump_secs:.0f}s): {dump_paths[0]}")
                # A length is not a verdict (26.08.2026). One unbroken block of
                # digital silence this long is not a quiet room — it is a capture
                # that stopped hearing — and the user has to learn that NOW,
                # while the meeting can still be re-recorded from the other side,
                # not days later from the transcript.
                if dump_gap >= self._MEETING_SILENT_GAP_WARN_SEC:
                    print(f"‼️ {dump_gap / 60.0:.0f} min of the capture is pure silence")
                    with contextlib.suppress(Exception):
                        self._tray.notify(
                            "Pysar",
                            self._t("notif.silentGapTitle"),
                            self._t("notif.silentGapMsg", minutes=f"{dump_gap / 60.0:.0f}"),
                        )
                with contextlib.suppress(Exception):
                    self._tray.notify(
                        "Pysar",
                        self._t("notif.rawAudioTitle"),
                        self._t(
                            "notif.rawAudioMsg",
                            minutes=f"{dump_secs / 60.0:.0f}",
                            path=dump_paths[0],
                        ),
                    )
            # Rotate the meeting archive only now — the tally above is the whole
            # point of the recovery buffer and must be counted before anything on
            # disk is touched. A settings dict without the key deletes nothing.
            with contextlib.suppress(Exception):
                prune_meetings(self._settings.get("meeting_keep_last", MEETING_KEEP_ALL))
            if saved_path:
                self._tray.notify(
                    "Pysar",
                    self._t("notif.meetingSavedTitle"),
                    self._t("notif.meetingSavedMsg", path=saved_path),
                )
            # Розділення спікерів іде ОСТАННІМ і в окремому потоці: транскрипт уже
            # збережений і про нього вже сказано, тож будь-який збій тут не може
            # відібрати в користувача результат зустрічі.
            diar_on = bool(
                sidecar_path and dump_paths and self._settings.get("meeting_diarize", True)
            )
            if late or diar_on:
                threading.Thread(
                    target=self._finish_meeting_tail,
                    args=(late, sidecar_path, list(dump_paths or []), diar_on),
                    daemon=True,
                ).start()

    def _finish_meeting_tail(self, late, sidecar_path, dump_paths: list, diar_on: bool) -> None:
        """Після «Стоп», у фоні: дочекатись віспера → закрити файл → розділити.

        Розділення читає сайдкар, тож стартувати, поки воркер ще дописує, означає
        розкласти по голосах недописаний запис, а підмінити `.md` під відкритим
        дескриптором — загубити хвіст у відвʼязаному файлі."""
        if late is not None:
            worker, tf = late
            worker.join()
            with contextlib.suppress(Exception):
                tf.close()
            if self._transcript_file is tf:
                self._transcript_file = None
        if diar_on:
            self._diarize_meeting(Path(sidecar_path), list(dump_paths))

    def _meeting_cool_gate(self) -> bool:
        """Пауза на перегрів ПІД ЧАС розділення голосів після «Стоп».

        🔴 11.09.2026. Сторож тут працював і раніше — але мовчки, зсередини
        рушія: у меню весь час висіло «Розділяю спікерів…», і пауза на охолодження
        виглядала як зависання. Тепер температуру видно в тому ж рядку меню, а
        після охолодження напис повертається на місце."""
        gate = thermal.gate()
        if not gate.enabled_for("meeting"):
            return True

        def state(holding: bool, temp: float | None) -> None:
            with contextlib.suppress(Exception):
                msg = (
                    self._t("st.diarCooling", t=round(temp))
                    if holding and temp is not None
                    else self._t("st.diarRunning")
                )
                self._tray.set_status(msg)
                self._tray.show_hud(msg, "recognizing", icon="thermo" if holding and temp is not None else "voices")

        return gate.wait(on_state=state, scope="meeting")

    def _diarize_meeting(self, sidecar: "Path", dumps: list) -> None:
        """Прохід по спікерах після Стоп. Пише ОКРЕМИЙ файл поруч із транскриптом.

        Живий `.md` не відкривається: розділення — це похідне, і воно не має
        права зіпсувати запис зустрічі, який трапляється один раз."""
        audio = diarize.audio_map(dumps)
        if not audio:
            return
        labels = {"sys": self._t("transcript.spk.sys"), "mic": self._t("transcript.spk.mic")}
        try:
            if not diarize.is_ready():
                # Користувач увімкнув режим, але моделі так і не докачались —
                # мовчати тут не можна: він чекає на файл, якого не буде.
                ok, msg = diarize.ensure_ready()
                if not ok:
                    self._tray.notify("Pysar", self._t("notif.diarNotReadyTitle"), msg)
                    return
            self._tray.set_status(self._t("st.diarRunning"))
            # Рядок у меню ніхто не бачить, поки меню закрите: 11.09.2026 автор
            # 3 хв дивився на «спокійну» іконку й вирішив, що нічого не стартувало.
            with contextlib.suppress(Exception):
                self._tray.show_hud(self._t("st.diarRunning"), "recognizing", icon="voices")
            out = diarize.label_transcript(
                sidecar,
                audio,
                labels=labels,
                speakers=int(self._settings.get("diar_speakers", 0) or 0),
                gate=self._meeting_cool_gate,
                diarize_mic=bool(self._settings.get("diar_mic", False)),
            )
        except Exception as e:
            print(f"⚠️ diarization failed: {e}")
            with contextlib.suppress(Exception):
                self._tray.notify("Pysar", self._t("notif.diarFailedTitle"), str(e)[:160])
            return
        finally:
            # 🔴 06.09.2026: раніше статус скидався ЛИШЕ на успіху, тож будь-яка
            # помилка лишала меню назавжди на «Розділяю спікерів…» — автор бачив
            # завислий пункт, який не зникає. Статус — це індикатор роботи, а не
            # її результат: він мусить гаснути на КОЖНОМУ виході.
            with contextlib.suppress(Exception):
                self._tray.set_status(self._t("st.meetingOff"))
                if not self._recording and not self._meeting:
                    self._tray.hide_hud()
        print(f"🗣 speakers split → {out}")
        if self._transcript_window is not None:
            with contextlib.suppress(Exception):
                turns = None
                with contextlib.suppress(Exception):
                    from .history import parse_turns

                    turns = parse_turns(Path(out).read_text(encoding="utf-8"), max_turns=2000)
                self._transcript_window.set_done_voices(self._count_voices(out), str(out), turns)
        with contextlib.suppress(Exception):
            self._tray.notify(
                "Pysar", self._t("notif.diarDoneTitle"), self._t("notif.diarDoneMsg", path=str(out))
            )

    # ── Mode selection ───────────────────────────────────────────────────────
    def _on_mode_select(self, code: str) -> None:
        self._mode = code
        # Persist so the chosen language survives a restart.
        self._settings["mode"] = code
        save_settings(self._settings)
        self._tray.set_current_mode(code)  # update the menu checkmark
        self._tray.set_status(self._t("st.mode", label=MODE_LABELS[code]))
        # Reflect the language in the menu-bar icon for instant confirmation,
        # unless a record/transcribe cycle or an active meeting owns the title.
        if not self._recording and not self._busy and not self._meeting:
            self._tray.set_title(self._idle_title())

    # ── Recording-archive settings ───────────────────────────────────────────
    def _on_toggle_save(self, enabled: bool) -> None:
        self._settings["save_recordings"] = enabled
        save_settings(self._settings)
        self._tray.set_status(self._t("st.saving") if enabled else self._t("st.memoryOnly"))

    def _on_toggle_dataset(self, enabled: bool) -> None:
        self._settings["tts_dataset"] = enabled
        save_settings(self._settings)
        self._recorder.set_dataset(enabled)
        self._tray.set_status(self._t("st.datasetOn") if enabled else self._t("st.datasetOff"))

    def _on_set_keep_last(self, n: int) -> None:
        self._settings["keep_last"] = n
        save_settings(self._settings)
        self._tray.set_status(self._t("st.keepLast", n=n))

    # ── Speech profiles ───────────────────────────────────────────────────────
    # Identity is (name, language) throughout: the same name may exist once per
    # language (a uk "Я" and a ru "Я" are two different profiles), so every
    # caller here is expected to know and pass the language rather than have it
    # re-derived by an ambiguous name-only lookup.
    def _on_toggle_profile(self, name: str, language: str, active: bool) -> None:
        # A profile belongs to its own language group, independent of the current
        # mode — toggling "English" affects the en group, "Розробка" the uk group.
        group = self._settings["active_profiles"].setdefault(language, [])
        if active and name not in group:
            group.append(name)
        elif not active and name in group:
            group.remove(name)
        save_settings(self._settings)
        self._tray.set_status(self._t("st.profileOn" if active else "st.profileOff", name=name))

    def _on_save_profile(
        self,
        name: str,
        language: str,
        prompt: str,
        original_name: str | None,
        original_language: str | None = None,
        enhance: dict | str | None = None,
    ) -> tuple[list[dict] | None, str | None]:
        """Add or edit a profile from the Settings-window editor. Returns
        (updated_profiles | None, error). Keeps the active group in sync when a
        profile is renamed or re-languaged, so a toggled-on group doesn't lose
        its member or bleed into the wrong language's group."""
        updated, err = upsert_profile(
            self._settings["profiles"],
            name,
            language,
            prompt,
            original_name,
            original_language=original_language,
            enhance=enhance if isinstance(enhance, dict) else None,
        )
        if err:
            return None, err
        if enhance == "off":  # «свій стиль» вимкнено в картці профілю → вернутись до глобального
            for p in updated:
                if p.get("name") == name and (p.get("language") or "uk") == language:
                    p.pop("enhance", None)
        if original_name and (original_name != name or original_language != language):
            old_group = self._settings["active_profiles"].get(original_language or language, [])
            if original_name in old_group:
                old_group.remove(original_name)
                new_group = self._settings["active_profiles"].setdefault(language, [])
                if name not in new_group:
                    new_group.append(name)
        self._settings["profiles"] = updated
        save_settings(self._settings)
        return updated, None

    def _on_delete_profile(self, name: str, language: str) -> list[dict]:
        """Remove a profile and drop it from its active group."""
        self._settings["profiles"] = remove_profile(self._settings["profiles"], name, language)
        group = self._settings["active_profiles"].get(language, [])
        if name in group:
            group.remove(name)
        save_settings(self._settings)
        return self._settings["profiles"]

    def _on_import_profiles(
        self, text: str, force: bool = False
    ) -> tuple[list[dict] | None, int, str | None, list[str]]:
        """Parse pasted JSON, merge into the library, persist. Returns
        (updated_profiles | None, added_count, error, conflicts) for the tray to
        react. If the import would silently overwrite an existing profile under
        a different name/prompt and `force` isn't set, nothing is saved — the
        conflicting names come back so the UI can ask before it happens."""
        incoming, err = parse_imported(text)
        if err:
            return None, 0, err, []
        conflicts = import_conflicts(self._settings["profiles"], incoming)
        if conflicts and not force:
            return None, 0, None, conflicts
        self._settings["profiles"] = merge_profiles(self._settings["profiles"], incoming)
        save_settings(self._settings)
        return self._settings["profiles"], len(incoming), None, []

    def _on_select_mic(self, name: str | None) -> None:
        self._settings["mic"] = name
        save_settings(self._settings)
        self._recorder.set_device(name)
        self._tray.set_status(self._t("st.mic", name=name) if name else self._t("st.defaultMic"))

    def _initial_launch_at_login(self) -> bool:
        """The checkmark's starting state. Prefer the OS's real SMAppService
        status so the toggle reflects reality after a reboot (and after the user
        changes it in System Settings); fall back to our saved setting only when
        the status can't be read. Reconcile the saved value to what we found."""
        real = login_item_enabled()
        if real is None:
            return bool(self._settings.get("launch_at_login", False))
        if self._settings.get("launch_at_login") != real:
            self._settings["launch_at_login"] = real
            save_settings(self._settings)
        return real

    def _on_toggle_login(self, enabled: bool) -> None:
        self._settings["launch_at_login"] = enabled
        save_settings(self._settings)
        self._tray.set_status(self._t("st.loginOn") if enabled else self._t("st.loginOff"))

    def _on_set_theme(self, theme: str) -> None:
        self._settings["ui_theme"] = theme
        save_settings(self._settings)
        if self._transcript_window is not None:
            self._transcript_window.apply_theme(theme)

    def _on_set_lang(self, lang: str) -> None:
        self._settings["ui_lang"] = lang
        self._ui_lang = lang  # keep status-line strings in the new language
        save_settings(self._settings)

    def _on_set_sound_cues(self, on: bool) -> None:
        self._settings["sound_cues"] = bool(on)
        save_settings(self._settings)

    def _on_set_sound_cues_meeting(self, on: bool) -> None:
        self._settings["sound_cues_meeting"] = bool(on)
        save_settings(self._settings)

    def _on_set_whisper_mode(self, on: bool) -> None:
        self._settings["whisper_mode"] = bool(on)
        save_settings(self._settings)

    def _on_set_sound_cues_volume(self, vol: str) -> None:
        self._settings["sound_cues_volume"] = vol if vol in sounds.VOLUMES else "normal"
        save_settings(self._settings)
        self._cue("start")  # preview at the new volume

    def _on_set_dictation_mode(self, mode: str) -> None:
        self._settings["dictation_mode"] = mode if mode in ("batch", "streaming") else "batch"
        save_settings(self._settings)
        self._tray.set_status(
            self._t("st.dictStreaming" if mode == "streaming" else "st.dictBatch")
        )

    # ── Transcribe-everything (meeting) settings ──────────────────────────────
    # ── Enhance (post-dictation LLM styling) settings ─────────────────────────
    def _on_set_enhance_enabled(self, on: bool) -> None:
        self._settings["enhance_enabled"] = bool(on)
        save_settings(self._settings)
        if on:
            # Warm the model in the background so the first dictation isn't cold.
            threading.Thread(
                target=postprocessor.preload,
                args=(self._settings.get("enhance_model", ""),),
                daemon=True,
            ).start()

    def _on_set_enhance_model(self, model: str) -> None:
        self._settings["enhance_model"] = (model or "").strip()
        save_settings(self._settings)
        if self._settings.get("enhance_enabled"):
            threading.Thread(
                target=postprocessor.preload,
                args=(self._settings["enhance_model"],),
                daemon=True,
            ).start()

    def _on_set_enhance_style(self, style: str) -> None:
        allowed = {"custom"} | {p["key"] for p in STYLE_PRESETS}
        self._settings["enhance_style"] = style if style in allowed else "custom"
        save_settings(self._settings)

    def _enhance_status(self) -> dict:
        """Lazy Ollama probe for the settings screen (called on open, no polling)."""
        return {"alive": postprocessor.is_ollama_alive(), "models": postprocessor.list_models()}

    def _on_set_meeting_mic(self, on: bool) -> None:
        self._settings["meeting_capture_mic"] = bool(on)
        save_settings(self._settings)

    def _on_set_meeting_save(self, on: bool) -> None:
        self._settings["meeting_save_file"] = bool(on)
        save_settings(self._settings)

    def _on_set_meeting_on_top(self, on: bool) -> None:
        self._settings["meeting_on_top"] = bool(on)
        save_settings(self._settings)

    def _on_set_meeting_lang(self, mode: str | None) -> None:
        # None / unknown → inherit the live dictation mode at capture time.
        self._settings["meeting_mode"] = mode if mode in MODES else None
        save_settings(self._settings)

    def _on_set_meeting_prompt(self, text: str) -> None:
        self._settings["meeting_prompt"] = (text or "").strip()
        save_settings(self._settings)

    def _on_set_meeting_diarize(self, enabled: bool) -> None:
        self._settings["meeting_diarize"] = bool(enabled)
        save_settings(self._settings)

    def _on_set_ft_diarize(self, enabled: bool) -> None:
        self._settings["ft_diarize"] = bool(enabled)
        save_settings(self._settings)

    def _on_set_diar_speakers(self, count: int) -> None:
        # 0 = «хай рахує сам». Стеля 12 — не обмеження рушія, а межа, за якою
        # ручне число вже не памʼятається, а вгадується.
        try:
            n = int(count)
        except Exception:
            n = 0
        self._settings["diar_speakers"] = n if 2 <= n <= 12 else 0
        save_settings(self._settings)

    def _on_set_thermal_mode(self, mode: str) -> None:
        """Наскільки берегти залізо. Застосовується ОДРАЗУ, не з наступного
        запуску: сторож живе один на процес, і робота, що вже йде, питає саме
        його на кожному шматку."""
        from . import thermal

        m = str(mode or "normal")
        if m not in thermal.PROFILES:
            m = thermal.DEFAULT_MODE
        self._settings["thermal_mode"] = m
        save_settings(self._settings)
        thermal.gate().set_mode(m)

    def _on_set_diar_mic(self, on: bool) -> None:
        # Дефолт — ні: доріжка мікрофона має одного власника, і 12.09.2026 саме
        # кластеризація по ній намалювала «❓ Невпізнаних». Але буває й друга
        # людина в тій самій кімнаті — тоді вимикач тут.
        self._settings["diar_mic"] = bool(on)
        save_settings(self._settings)

    def _on_set_thermal_meeting(self, on: bool) -> None:
        """Вмикач сторожа на розділенні голосів після зустрічі."""
        self._settings["thermal_meeting"] = bool(on)
        save_settings(self._settings)
        from . import thermal

        thermal.gate().set_scope("meeting", bool(on))

    def _on_set_thermal_ft(self, on: bool) -> None:
        """Вмикач сторожа на черзі транскрибації файлів."""
        self._settings["thermal_ft"] = bool(on)
        save_settings(self._settings)
        from . import thermal

        thermal.gate().set_scope("files", bool(on))

    def _on_diar_install(self, progress) -> tuple[bool, str]:
        """Докачка рушія й моделей на вимогу. Викликається з фонового потоку
        вікна налаштувань — головний потік не можна тримати хвилинами."""
        return diarize.ensure_ready(progress)

    def _on_set_meeting_source_mode(self, mode: str) -> None:
        self._settings["meeting_source_mode"] = mode if mode in ("off", "fast", "smart") else "off"
        save_settings(self._settings)

    def _on_set_meeting_prompt_source(self, source: str) -> None:
        self._settings["meeting_prompt_source"] = (
            source if source in ("custom", "profiles") else "custom"
        )
        save_settings(self._settings)

    def _on_set_transcripts_dir(self, path: str) -> None:
        """Output folder for BOTH transcript writers (meeting + file). Empty
        string means "back to the built-in folder"."""
        self._settings["transcripts_dir"] = (path or "").strip()
        save_settings(self._settings)

    def _on_set_ft_prompt(self, text: str) -> None:
        self._settings["ft_prompt"] = (text or "").strip()
        save_settings(self._settings)

    def _on_set_ft_prompt_source(self, source: str) -> None:
        self._settings["ft_prompt_source"] = source if source in ("auto", "custom") else "auto"
        save_settings(self._settings)

    def _on_save_saved_prompt(self, name: str, text: str) -> None:
        # Upsert by name so re-saving a preset refines it instead of duplicating.
        name, text = (name or "").strip(), (text or "").strip()
        if not name or not text:
            return
        bank = [p for p in self._settings.get("saved_prompts", []) if p.get("name") != name]
        bank.append({"name": name, "text": text})
        self._settings["saved_prompts"] = bank
        save_settings(self._settings)

    def _on_delete_saved_prompt(self, name: str) -> None:
        self._settings["saved_prompts"] = [
            p for p in self._settings.get("saved_prompts", []) if p.get("name") != name
        ]
        save_settings(self._settings)

    def _on_set_meeting_keep(self, n: int) -> None:
        """How many meeting recordings survive on disk. Its own setting, never
        keep_last: a call is heavier and less repeatable than a dictation, and
        MEETING_KEEP_ALL (0) switches rotation off entirely for exactly that."""
        n = int(n)
        if n not in MEETING_KEEP_OPTIONS:
            return
        self._settings["meeting_keep_last"] = n
        save_settings(self._settings)
        self._tray.set_status(
            self._t("st.meetingKeepAll")
            if n == MEETING_KEEP_ALL
            else self._t("st.meetingKeep", n=n)
        )

    def _on_set_meeting_hidden(self, on: bool) -> None:
        self._settings["meeting_hidden"] = bool(on)
        save_settings(self._settings)
        # Live: flip the island right now, even in the middle of a recording.
        win = self._transcript_window
        if win is not None and self._meeting and not self._meeting_stopping:
            if on:
                win.hide()
            elif not win.is_shown():
                win.show(self._t("transcript.title"), since=getattr(self._tray, "_meeting_since", None))

    def _on_set_meeting_opacity(self, value: float) -> None:
        with contextlib.suppress(Exception):
            v = max(0.0, min(1.0, float(value)))
            self._settings["meeting_island_opacity"] = v
            save_settings(self._settings)
            if self._transcript_window is not None:
                self._transcript_window.set_opacity(v)

    def _on_island_frame_change(self, frame: dict) -> None:
        # Persist the floating island's position/size so it reopens where the
        # user left it. Called on every move/resize from the window delegate.
        with contextlib.suppress(Exception):
            self._settings["meeting_island_frame"] = {
                "x": float(frame["x"]),
                "y": float(frame["y"]),
                "w": float(frame["w"]),
                "h": float(frame["h"]),
            }
            save_settings(self._settings)

    def _on_capture_hotkey(self, slot: str) -> None:
        """Capture the next keypress and rebind `slot` to it, live (no relaunch).
        `slot` is "__toggle__" (dictation), a language code (switch), or
        "set:<index>" (a profile set's override binding)."""

        def apply(binding: dict) -> None:
            kc, mods = binding["keycode"], binding["mods"]
            if not is_bindable(kc, mods):
                # A bare printable key would also type — make the user add a modifier.
                self._tray.set_status(self._t("st.needMod"))
                return
            if slot == "__toggle__":
                self._settings["hotkey"] = {"keycode": kc, "mods": mods}
            elif slot.startswith("set:"):
                idx = int(slot[4:])
                sets = self._settings["profile_sets"]
                if 0 <= idx < len(sets):
                    sets[idx]["keycode"], sets[idx]["mods"] = kc, mods
            else:
                for h in self._settings["lang_hotkeys"]:
                    if h["action"] == slot:
                        h["keycode"], h["mods"] = kc, mods
                        break
            save_settings(self._settings)
            self._apply_bindings()
            self._tray.update_hotkeys(self._settings["hotkey"], self._settings["lang_hotkeys"])
            self._tray.set_status(self._t("st.hotkeySet", label=binding_label(kc, mods)))

        self._listener.begin_capture(apply)

    def _on_clear_hotkey(self, action: str) -> None:
        """Reset a slot's shortcut, live. A language slot goes back to unassigned;
        a "set:<index>" slot reverts to its default ⌃⌥<digit> (keycode None)."""
        if action.startswith("set:"):
            idx = int(action[4:])
            sets = self._settings["profile_sets"]
            label = sets[idx]["name"] if 0 <= idx < len(sets) else action
            if 0 <= idx < len(sets):
                sets[idx]["keycode"], sets[idx]["mods"] = None, []
        else:
            label = MODE_LABELS.get(action, action)
            for h in self._settings["lang_hotkeys"]:
                if h["action"] == action:
                    h["keycode"], h["mods"] = None, []
                    break
        save_settings(self._settings)
        self._apply_bindings()
        self._tray.update_hotkeys(self._settings["hotkey"], self._settings["lang_hotkeys"])
        self._tray.set_status(self._t("st.cleared", label=label))

    # ── Profile sets ──────────────────────────────────────────────────────────
    def _apply_bindings(self) -> None:
        """Rebuild the listener's binding table from the live settings — toggle,
        language switches and the ⌃⌥<digit> profile-set combos together."""
        self._listener.set_bindings(
            self._settings["hotkey"],
            self._settings["lang_hotkeys"],
            set_hotkey_bindings(self._settings["profile_sets"]),
        )

    def _on_save_set(self, index, name: str, members: list):
        """Create (index None) or replace (index given) a profile set. Returns
        (sets, error); the set hotkeys are re-bound so ⌃⌥<digit> works at once.

        Each member is `{"name": ..., "language": ...}` — kept as a pair (not
        just a name) so a set can't get confused between two profiles that
        share a name in different languages."""
        name = (name or "").strip()
        if not name:
            return self._settings["profile_sets"], "A set needs a name."
        members = [
            m
            for m in (members or [])
            if isinstance(m, dict) and m.get("name") and m.get("language")
        ]
        sets = self._settings["profile_sets"]
        if index is None:
            if len(sets) >= MAX_PROFILE_SETS:
                return sets, f"At most {MAX_PROFILE_SETS} sets."
            sets.append({"name": name, "members": members})
        elif 0 <= index < len(sets):
            sets[index] = {"name": name, "members": members}
        else:
            return sets, "Set not found."
        save_settings(self._settings)
        self._apply_bindings()
        return sets, None

    def _on_delete_set(self, index: int) -> list[dict]:
        sets = self._settings["profile_sets"]
        if 0 <= index < len(sets):
            sets.pop(index)
            save_settings(self._settings)
            self._apply_bindings()
        return sets

    def _on_activate_set(self, index: int) -> None:
        """Make a set's members the entire active selection (⌃⌥<digit> or the
        Settings button). Replaces every language group at once."""
        sets = self._settings["profile_sets"]
        if not (0 <= index < len(sets)):
            return
        s = sets[index]
        self._settings["active_profiles"] = regroup_active(self._settings["profiles"], s["members"])
        save_settings(self._settings)
        self._tray.set_active_profiles(self._settings["active_profiles"])
        self._tray.set_status(self._t("st.setOn", name=s["name"]))

    # ── Permissions ──────────────────────────────────────────────────────────
    def _request_permissions(self) -> None:
        """Fire the Input Monitoring / Accessibility system dialogs (macOS).

        Off the main thread — both calls can block on TCC IPC. Denials are not
        fatal here: the hotkey listener keeps polling for Input Monitoring, and
        the paste path falls back to the clipboard without Accessibility.
        """
        if sys.platform != "darwin":
            return
        from .backend import _permissions

        if _permissions.input_monitoring_status() != _permissions.GRANTED:
            print("🔐 requesting Input Monitoring permission…")
            _permissions.request_input_monitoring()
        if not _permissions.ensure_accessibility(prompt=True):
            print("⚠️ Accessibility not granted — paste falls back to the clipboard")

    # ── Whisper health ───────────────────────────────────────────────────────
    def _check_whisper(self) -> None:
        time.sleep(0.5)
        if not is_alive():
            # title first, then the explicit state: the latest write wins in the tray
            self._tray.set_title("⚠️")
            self._tray.set_status(self._t("st.whisperDown"))
            self._tray.set_state(TrayKind.ERROR, ERR_WHISPER)

    def _on_start_whisper(self) -> None:
        """Popover button «Start recognition»: bring the server up, show progress."""
        self._tray.set_state(TrayKind.STARTING)
        ok = server.ensure_running()
        if ok:
            self._tray.set_title(self._idle_title())
            self._tray.set_status(self._t("tray.ready"))
        else:
            self._tray.set_title("⚠️")
            self._tray.set_status(self._t("st.whisperDown"))
            self._tray.set_state(TrayKind.ERROR, ERR_WHISPER)

    def _prefetch_diar(self) -> None:
        """Докачати рушій і моделі розділення спікерів мовчки, до першої зустрічі.

        🔴 12.09.2026, урок із чужої установки: режим був вимкнений дефолтом, а
        моделі качались рівно на вмикання — тож у Каті не сталось ні першого, ні
        другого, і в звіті це виглядало як «розділення не працює». Тепер режим
        увімкнений, отже ~110 МБ мусять приїхати ЗАЗДАЛЕГІДЬ: докачка на «Стоп»
        — це хвилини очікування на вже готовому записі.

        Тихо тільки доти, доки все добре: про невдачу кажемо вголос, бо мовчазний
        провал — це рівно той клас, на якому ми щойно спіймались."""
        time.sleep(5.0)  # не змагатися за мережу й диск зі стартом віспера
        if not self._settings.get("meeting_diarize", True) or diarize.is_ready():
            return
        ok, msg = diarize.ensure_ready()
        if ok:
            self._tray.notify(
                "Pysar", self._t("notif.diarReadyTitle"), self._t("notif.diarReadyMsg")
            )
        else:
            self._tray.notify("Pysar", self._t("notif.diarFailTitle"), msg)

    def _warm_whisper(self) -> None:
        """If the server is down (jetsam reaped it during standby), bring it back
        on a background thread so model load overlaps with the user speaking. The
        normal case — server already up — returns instantly without a thread."""
        if server.is_up():
            return

        def _go() -> None:
            self._tray.set_status(self._t("st.whisperStarting"))
            self._tray.set_state(TrayKind.STARTING)
            server.ensure_running()

        threading.Thread(target=_go, daemon=True).start()


def main() -> None:
    """Console-script entry point (see pyproject.toml [project.scripts])."""
    from .logsetup import setup_logging

    log = setup_logging()  # tee stdout/stderr to a file + catch crashes
    if log:
        print(f"📝 logging to {log}")
    VoiceTyper().run()


if __name__ == "__main__":
    main()
