"""
Local speech-to-text dictation for macOS -- menubar app.

Workflow:
    Press Cmd+Shift+9 (or menubar > Start recording)
    speak
    Press Cmd+Shift+9 again (or menubar > Stop recording)
    -> text is transcribed and inserted at the cursor (Cmd+V).

Hotkey pressed during transcription = cancel (result is discarded).

Menubar icon shows state:
    idle           🎤  (or Resources/menubar-idle.png)
    recording      🔴  (or Resources/menubar-recording.png)
    transcribing   ⏳  (or Resources/menubar-transcribing.png)

Menu contains: Start/Stop toggle, History (last 5 -- click copies to
clipboard), Mode (Plain/Translate), Language (German/English/Auto-detect),
"Fit text at cursor" (on by default), "Play sounds" (off by default),
"Launch at login" (macOS 13+), "Reset permissions...", and a model info
line.

First-time setup:
    uv sync                                    # install dependencies
    uv run python dictate.py --download        # preload model (~1.5 GB)
    bash launcher/build.sh                     # compile Swift launcher
    open Dictate.app                           # start the app
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

import numpy as np
import rumps
from PyObjCTools.AppHelper import callAfter

# pynput (still as of 1.8.2) looks up AXIsProcessTrusted on the HIServices
# module. pyobjc 12.2.1 did not expose it there -- it lived only on
# ApplicationServices -- and without this shim the Listener thread crashed on
# start with KeyError: 'AXIsProcessTrusted', so the global hotkey silently
# never fired. pyobjc 12.2.2 exposes it on HIServices again, which makes the
# shim a no-op there; it stays as a guard against the regression coming back
# and against older pyobjc. Must run before `from pynput...` so the patched
# symbol is in place when pynput's darwin backend is imported.
try:
    import HIServices  # type: ignore[import-not-found]
    from ApplicationServices import (  # type: ignore[import-not-found]
        AXIsProcessTrusted as _AXIsProcessTrusted,
    )
    HIServices.AXIsProcessTrusted = _AXIsProcessTrusted
except Exception as _e:  # noqa: BLE001
    print(f"[pynput-shim] could not patch HIServices.AXIsProcessTrusted: {_e}", file=sys.stderr)

from pynput.keyboard import HotKey, Key, KeyCode, Listener

from audio import (
    AudioEngineError,
    MicPermissionError,
    ensure_mic_access,
    mic_authorization_status,
    record_audio,
)
from modes import MLX_LOCK, MODES, Mode, preload_llm, safe_transform
from focus import read_focused_field
from textrules import Replacements, drop_invented, fit_insertion

# ============================================================================
# Configuration
# ============================================================================

MODEL = "mlx-community/whisper-large-v3-turbo-german-f16"
DEFAULT_LANGUAGE: str | None = "de"  # None = auto-detect

# (Menu label, Whisper language code or None for auto)
AVAILABLE_LANGUAGES: list[tuple[str, str | None]] = [
    ("German", "de"),
    ("English", "en"),
    ("Auto-detect", None),
]

# Domain vocabulary, handed to Whisper as `initial_prompt`. Whisper treats the
# prompt as text that preceded the audio, so it biases the decoder towards
# these spellings without constraining it: "Exel" -> "Access", "Heirox" ->
# "Hyrox", "PAYOE" -> "PoE". Two rules when editing it:
#
#   1. Keep it a bare comma-separated term list. A sentence-shaped prompt gets
#      echoed into the transcript of unrelated audio (prompt hallucination,
#      the same failure class as the silence hallucination guarded in
#      _worker()). Terms are not sentences, so there is nothing to continue.
#   2. Keep it short. The prompt window is 224 tokens; anything past that is
#      silently dropped, so a long list would quietly lose its tail.
#
# Only add words Whisper actually gets wrong. Every entry costs window budget
# and adds a little pull towards itself.
VOCABULARY: tuple[str, ...] = (
    # Network / ZHAW
    "ZHAW", "SD-Access", "Fabric", "Catalyst Center", "Catalyst 9300",
    "Catalyst 9500", "PoE", "UPoE", "Multigig", "Access Point", "Uplink",
    "Distribution", "Border", "VLAN", "VRF", "BGP", "LISP", "WLC", "ISE",
    "Infoblox", "SWIM", "Lifecycle", "End of Life", "IP-Adresse", "VN",
    # Tooling
    "Claude Code", "MCP-Server", "Skill", "Repo", "Confluence", "Jira",
    "Topdesk", "CLAUDE.md",
    # Sport
    "Hyrox",
)

# Set DICTATE_NO_VOCAB=1 to transcribe without the bias and compare.
INITIAL_PROMPT: str | None = (
    None if os.environ.get("DICTATE_NO_VOCAB") == "1"
    else ", ".join(VOCABULARY) + "."
)

# Fixed rewrites applied to every transcript: (what Whisper writes, what you
# want). Whole words, case-insensitive, spaces and hyphens interchangeable,
# see textrules.Replacements. Use it for what VOCABULARY cannot fix: a
# mishearing that keeps coming back, or a term past the first 30 s, where
# the prompt no longer biases anything. Keep entries unambiguous: "Exel" for
# "Access" would also rewrite a misspelt Excel.
REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("Heirox", "Hyrox"),
    ("PAYOE", "PoE"),
)
_REPLACEMENTS = Replacements(REPLACEMENTS)

# Segments above this are repetition loops and get dropped in transcribe().
# Same value as Whisper's own fallback threshold. Normal speech sits at 0.6
# to 1.0.
COMPRESSION_RATIO_MAX = 2.4

# Energy gate in keep_speech(): only stretches louder than the recording's
# own noise floor reach Whisper. See keep_speech() for how they combine.
GATE_FRAME = 480                 # 30 ms at 16 kHz
GATE_FLOOR_FACTOR = 3.0          # speech frame = louder than 3x the floor
GATE_MIN_RMS = 0.003             # never call anything this quiet speech
GATE_LOUD_RMS = 0.01             # always speech (about -40 dBFS), see below
GATE_MIN_SPEECH_FRAMES = 5       # < 150 ms of speech total -> nothing said
GATE_MERGE_SECONDS = 1.0         # pauses shorter than this stay in
GATE_PAD_SECONDS = 0.3           # kept before/after each speech run
GATE_JOIN_SECONDS = 0.5          # zeros between joined runs

SAMPLE_RATE = 16_000
MAX_RECORDING_SECONDS = 120
HISTORY_SIZE = 5

HOTKEY_MODIFIERS: frozenset = frozenset({Key.cmd, Key.shift})
HOTKEY_TRIGGER = KeyCode.from_char("9")

SOUND_START = "/System/Library/Sounds/Tink.aiff"
SOUND_STOP = "/System/Library/Sounds/Pop.aiff"
SOUND_CANCEL = "/System/Library/Sounds/Funk.aiff"

PASTE_DELAY_BEFORE = 0.05
PASTE_DELAY_AFTER = 0.40  # generous: slow apps (Slack, Notion) need this

# Emoji fallback for the menubar icon (used when no PNGs are bundled).
ICON_IDLE_EMOJI = "🎤"
ICON_RECORDING_EMOJI = "🔴"
ICON_TRANSCRIBING_EMOJI = "⏳"

# Optional template PNGs. If present, they are used as template images
# (auto-adapt to Dark/Light mode). Otherwise emoji fallback.
_PROJECT_DIR = Path(__file__).resolve().parent
_RESOURCES = _PROJECT_DIR / "Dictate.app" / "Contents" / "Resources"
ICON_IDLE_PNG = _RESOURCES / "menubar-idle.png"
ICON_RECORDING_PNG = _RESOURCES / "menubar-recording.png"
ICON_TRANSCRIBING_PNG = _RESOURCES / "menubar-transcribing.png"

# Swift launcher binary inside the bundle -- used for login item management,
# because SMAppService requires the caller's Bundle.main to be the .app
# (a Python child process doesn't satisfy that; the Swift launcher does).
_LAUNCHER_BIN = _PROJECT_DIR / "Dictate.app" / "Contents" / "MacOS" / "Dictate"


# ============================================================================
# NSPasteboard (via pyobjc, shipped with rumps)
# ============================================================================

try:
    from AppKit import NSPasteboard, NSPasteboardItem, NSPasteboardTypeString
    from Foundation import NSData

    _PASTEBOARD = NSPasteboard.generalPasteboard()
except Exception as _e:  # noqa: BLE001
    print(f"[clipboard] NSPasteboard unavailable ({_e}), falling back to pbcopy/pbpaste.")
    _PASTEBOARD = None
    NSPasteboardTypeString = None  # type: ignore[assignment]

# Public markers from nspasteboard.org. Clipboard history tools skip items
# that carry them, so a dictation on its way through the clipboard does not
# end up in someone's history.
CLIPBOARD_MARKERS = (
    "org.nspasteboard.TransientType",
    "org.nspasteboard.ConcealedType",
    "org.nspasteboard.AutoGeneratedType",
)

# One list per pasteboard item, (type, data) in the item's own order: readers
# take the first type they know.
ClipboardSnapshot = list[list[tuple[str, object]]]


def clipboard_snapshot(pasteboard) -> ClipboardSnapshot | None:
    """Every item and type on the pasteboard, read eagerly so it survives
    the pasteboard changing. None when an item lists types but hands out no
    data for any of them (macOS did not let us read it): restoring that
    would wipe what the user had, so the caller must not restore at all."""
    snapshot: ClipboardSnapshot = []
    for item in pasteboard.pasteboardItems() or []:
        types = list(item.types() or [])
        entries = [
            (t, data)
            for t in types
            if (data := item.dataForType_(t)) is not None
        ]
        if types and not entries:
            return None
        if entries:
            snapshot.append(entries)
    return snapshot


def clipboard_restore(pasteboard, snapshot: ClipboardSnapshot) -> None:
    """Replaces the pasteboard contents with the snapshot. An empty
    snapshot leaves it empty."""
    pasteboard.clearContents()
    items = []
    for entries in snapshot:
        item = NSPasteboardItem.alloc().init()
        for t, data in entries:
            item.setData_forType_(data, t)
        items.append(item)
    if items:
        pasteboard.writeObjects_(items)


def clipboard_write_transient(pasteboard, text: str) -> int:
    """Puts `text` on the pasteboard, marked for history tools to skip.
    Returns the change count right after the write, to tell later whether
    anyone else has written since."""
    item = NSPasteboardItem.alloc().init()
    for marker in CLIPBOARD_MARKERS:
        item.setData_forType_(NSData.data(), marker)
    item.setString_forType_(text, NSPasteboardTypeString)
    pasteboard.clearContents()
    pasteboard.writeObjects_([item])
    return pasteboard.changeCount()


def _clipboard_read() -> str:
    if _PASTEBOARD is not None:
        return _PASTEBOARD.stringForType_(NSPasteboardTypeString) or ""
    try:
        return subprocess.run(
            ["pbpaste"], capture_output=True, text=True, check=False
        ).stdout
    except Exception:  # noqa: BLE001
        return ""


def _clipboard_write(text: str) -> None:
    if _PASTEBOARD is not None:
        _PASTEBOARD.clearContents()
        _PASTEBOARD.setString_forType_(text, NSPasteboardTypeString)
        return
    subprocess.run(["pbcopy"], input=text, text=True, check=True)


# ============================================================================
# Transcription
# ============================================================================

def _longest_run_seconds(loud: np.ndarray) -> float:
    """Seconds of the longest run in `loud` (indices of frames above the
    speech threshold). Gaps of up to two frames are bridged, so a plosive
    does not split a word."""
    if len(loud) == 0:
        return 0.0
    longest = 0
    start = prev = int(loud[0])
    for f in loud[1:]:
        f = int(f)
        if f - prev > 3:
            longest = max(longest, prev - start + 1)
            start = f
        prev = f
    longest = max(longest, prev - start + 1)
    return longest * GATE_FRAME / SAMPLE_RATE


def keep_speech(audio: np.ndarray) -> tuple[np.ndarray, float]:
    """Cut the recording down to the stretches that carry speech.

    Whisper never ignores a window without speech: it hallucinates into it
    ("Vielen Dank.", a re-listing of VOCABULARY, repetition loops), and
    no_speech_prob does not flag it. So speechless audio must not reach it.
    Frames louder than GATE_FLOOR_FACTOR x the noise floor (the 20th
    percentile of frame RMS, i.e. the quiet parts of this recording) count
    as speech, and so does anything above GATE_LOUD_RMS. Speech runs closer than GATE_MERGE_SECONDS are merged, each
    run gets GATE_PAD_SECONDS on both sides so quiet word onsets survive,
    and the runs are joined with GATE_JOIN_SECONDS of zeros. Returns an
    empty array when nothing in the recording rises above the floor.

    The second value is the longest unbroken run of speech in seconds. It
    tells drop_invented() whether a "Vielen Dank." can have been said or
    was written on a cough."""
    n_frames = len(audio) // GATE_FRAME
    if n_frames == 0:
        return audio[:0], 0.0
    frames = audio[: n_frames * GATE_FRAME].reshape(n_frames, GATE_FRAME)
    frame_rms = np.sqrt(np.mean(frames**2, axis=1))
    floor = float(np.percentile(frame_rms, 20))
    # Capped at GATE_LOUD_RMS: someone who talks without a pause lifts the
    # 20th percentile to speech level, and 3x that would cut the quieter
    # syllables and shorten the measured speech runs.
    threshold = min(GATE_LOUD_RMS, max(floor * GATE_FLOOR_FACTOR, GATE_MIN_RMS))
    loud = np.flatnonzero(frame_rms > threshold)
    if len(loud) < GATE_MIN_SPEECH_FRAMES:
        print(
            f"[gate] floor={floor:.6f} threshold={threshold:.6f}: only "
            f"{len(loud)} frame(s) above it"
        )
        return audio[:0], 0.0

    longest_run = _longest_run_seconds(loud)
    frame_sec = GATE_FRAME / SAMPLE_RATE
    merge = int(GATE_MERGE_SECONDS / frame_sec)
    pad = int(GATE_PAD_SECONDS * SAMPLE_RATE)
    runs: list[list[int]] = []
    for f in loud:
        if runs and f - runs[-1][1] <= merge:
            runs[-1][1] = f
        else:
            runs.append([f, f])

    gap = np.zeros(int(GATE_JOIN_SECONDS * SAMPLE_RATE), dtype=audio.dtype)
    pieces: list[np.ndarray] = []
    last_end = 0
    for start_f, end_f in runs:
        start = max(start_f * GATE_FRAME - pad, last_end)
        end = min((end_f + 1) * GATE_FRAME + pad, len(audio))
        if pieces:
            pieces.append(gap)
        pieces.append(audio[start:end])
        last_end = end
    print(
        f"[gate] floor={floor:.6f} threshold={threshold:.6f}: kept "
        f"{sum(len(p) for p in pieces[::2]) / SAMPLE_RATE:.1f}s of "
        f"{len(audio) / SAMPLE_RATE:.1f}s in {len(runs)} run(s), longest "
        f"speech run {longest_run:.2f}s"
    )
    return np.concatenate(pieces), longest_run


def transcribe(
    audio: np.ndarray, language: str | None, *, use_vocabulary: bool = True
) -> str:
    """`use_vocabulary=False` skips VOCABULARY. Only the warmup needs that:
    it feeds literal zeros, and on speechless audio Whisper continues the
    prompt instead of ignoring it, so the smoke test would print a garbled
    re-listing of the vocabulary. Recordings are cut down by keep_speech()
    in _worker() first, so they reach this with the pauses removed."""
    import mlx_whisper

    # condition_on_previous_text=False: with it on, a window that looped
    # ("podcast, podcast, ...") is fed as the prompt of the next 30 s window
    # and the loop carries across. Off, every window after the first decodes
    # without a prompt, which also means VOCABULARY only biases the first
    # 30 s of a recording.
    kwargs: dict = {
        "path_or_hf_repo": MODEL,
        "condition_on_previous_text": False,
    }
    if language is not None:
        kwargs["language"] = language
    if use_vocabulary and INITIAL_PROMPT:
        kwargs["initial_prompt"] = INITIAL_PROMPT

    # MLX_LOCK (shared with the LLM in modes.py): MLX is not thread-safe
    # for concurrent GPU eval -- a preload, a cancelled-but-still-running
    # transcription, and a fresh one must never overlap.
    with MLX_LOCK:
        result = mlx_whisper.transcribe(audio, **kwargs)

    # Whisper retries a repetitive window at higher temperatures, but when
    # every retry fails it keeps the last one anyway. Drop those windows
    # here. no_speech_prob is no help: with a forced language and a prompt
    # it stays at 0.00 even on pure room noise.
    kept = []
    for seg in result.get("segments", []):
        if seg["compression_ratio"] > COMPRESSION_RATIO_MAX:
            print(
                f"[whisper] dropped repetitive segment "
                f"(compression_ratio={seg['compression_ratio']:.2f}): "
                f"{seg['text'][:80]!r}",
                file=sys.stderr,
            )
            continue
        kept.append(seg["text"])
    return "".join(kept).strip()


# ============================================================================
# Insert text
# ============================================================================

KVK_ANSI_V = 9  # physical V key; same position on QWERTY and QWERTZ


def _post_cmd_v() -> None:
    """Posts Cmd+V straight via Quartz with a fixed virtual keycode.

    Not pynput.Controller: its constructor reads the keyboard layout via
    TSMGetInputSourceProperty, which macOS 27 only allows on the main queue.
    Called from the transcription worker it trips a dispatch assert and the
    process dies with SIGTRAP (exit status 133).
    """
    from Quartz import (  # type: ignore[import-not-found]
        CGEventCreateKeyboardEvent,
        CGEventPost,
        CGEventSetFlags,
        kCGEventFlagMaskCommand,
        kCGHIDEventTap,
    )
    for key_down in (True, False):
        event = CGEventCreateKeyboardEvent(None, KVK_ANSI_V, key_down)
        CGEventSetFlags(event, kCGEventFlagMaskCommand)
        CGEventPost(kCGHIDEventTap, event)


def insert_text(text: str) -> None:
    if not text:
        print("[paste] Empty text, skipping.")
        return

    if _PASTEBOARD is None:
        _insert_text_plain(text)
        return

    snapshot = clipboard_snapshot(_PASTEBOARD)
    written = clipboard_write_transient(_PASTEBOARD, text)
    time.sleep(PASTE_DELAY_BEFORE)

    _post_cmd_v()

    time.sleep(PASTE_DELAY_AFTER)

    if snapshot is None:
        print("[paste] Old clipboard was not readable, leaving the dictation on it.")
        return
    # Someone copied something while we were pasting: their content wins.
    if _PASTEBOARD.changeCount() != written:
        print("[paste] Clipboard changed meanwhile, keeping the newer content.")
        return
    try:
        clipboard_restore(_PASTEBOARD, snapshot)
    except Exception as e:  # noqa: BLE001
        print(f"[paste] Clipboard restore failed: {e}", file=sys.stderr)


def _insert_text_plain(text: str) -> None:
    """insert_text without NSPasteboard (pbcopy/pbpaste): plain text only."""
    old = _clipboard_read()
    _clipboard_write(text)
    time.sleep(PASTE_DELAY_BEFORE)
    _post_cmd_v()
    time.sleep(PASTE_DELAY_AFTER)
    try:
        _clipboard_write(old)
    except Exception as e:  # noqa: BLE001
        print(f"[paste] Clipboard restore failed: {e}", file=sys.stderr)


# ============================================================================
# Permission diagnostics
# ============================================================================

def check_accessibility_permission() -> bool | None:
    """Returns True if Accessibility is granted, False if not, None if the
    check API is unavailable. Accessibility is required for simulating ⌘V
    via Quartz CGEventPost (paste-after-transcription).
    """
    try:
        from ApplicationServices import AXIsProcessTrusted  # type: ignore[import-not-found]
        return bool(AXIsProcessTrusted())
    except Exception as e:  # noqa: BLE001
        print(f"[permissions] Accessibility check unavailable: {e}", file=sys.stderr)
        return None


def check_input_monitoring_permission() -> bool | None:
    """Returns True if Input Monitoring (kTCCServiceListenEvent) is granted,
    False if denied/unknown, None if the check API is unavailable.

    Input Monitoring is a separate TCC category from Accessibility and must
    be granted for pynput's Listener to receive real key events -- without
    it, CGEventTap delivers stripped events (vk=0) and no hotkey can match.
    """
    try:
        import ctypes
        iokit = ctypes.CDLL(
            "/System/Library/Frameworks/IOKit.framework/IOKit"
        )
        iokit.IOHIDCheckAccess.restype = ctypes.c_uint32
        iokit.IOHIDCheckAccess.argtypes = [ctypes.c_uint32]
        # kIOHIDRequestTypeListenEvent = 1
        # Return: 0 = granted, 1 = denied, 2 = unknown
        result = iokit.IOHIDCheckAccess(1)
        return result == 0
    except Exception as e:  # noqa: BLE001
        print(f"[permissions] Input Monitoring check unavailable: {e}", file=sys.stderr)
        return None


BUNDLE_ID = "ch.hinn.dictate"
# tccutil service names of the three grants, in the order of the panes the
# user has to visit afterwards.
TCC_SERVICES: tuple[tuple[str, str], ...] = (
    ("ListenEvent", "Input Monitoring"),
    ("Accessibility", "Accessibility"),
    ("Microphone", "Microphone"),
)


def reset_permissions() -> list[str]:
    """Removes this bundle's entries from the three Privacy panes via
    tccutil. After a rebuild or a move, TCC keeps an entry that looks
    enabled but no longer matches the app, and only removing it helps.
    Returns the pane names whose reset failed."""
    failed: list[str] = []
    for service, pane in TCC_SERVICES:
        try:
            r = subprocess.run(
                ["/usr/bin/tccutil", "reset", service, BUNDLE_ID],
                capture_output=True,
                text=True,
                timeout=10,
            )
            ok = r.returncode == 0
            detail = (r.stderr or r.stdout).strip()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, str(e)
        print(f"[permissions] tccutil reset {service}: {'ok' if ok else 'FAILED'} {detail}")
        if not ok:
            failed.append(pane)
    return failed


# ============================================================================
# Sound feedback
# ============================================================================

def play_sound(path: str) -> None:
    if not Path(path).exists():
        return
    subprocess.Popen(
        ["afplay", path],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# ============================================================================
# Login Item (via the Swift launcher which has Bundle.main context)
# ============================================================================

def login_item_available() -> bool:
    return _LAUNCHER_BIN.exists()


def login_item_status() -> str:
    """Returns 'enabled', 'disabled', 'requires-approval', 'not-found',
    'unknown', or 'unavailable'."""
    if not login_item_available():
        return "unavailable"
    try:
        r = subprocess.run(
            [str(_LAUNCHER_BIN), "--login-item-status"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0:
            return (r.stdout.strip() or "unknown")
        return "unavailable"
    except Exception as e:  # noqa: BLE001
        print(f"[loginitem] status error: {e}", file=sys.stderr)
        return "unavailable"


def set_login_item(enable: bool) -> tuple[bool, str]:
    if not login_item_available():
        return False, "Launcher binary not found (run bash launcher/build.sh)."
    flag = "--register-login-item" if enable else "--unregister-login-item"
    try:
        r = subprocess.run(
            [str(_LAUNCHER_BIN), flag],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode == 0:
            return True, ""
        return False, (r.stderr or r.stdout or "unknown error").strip()
    except Exception as e:  # noqa: BLE001
        return False, str(e)


# ============================================================================
# Dictation engine
# ============================================================================

class Dictation:
    """Manages one record / transcribe cycle.

    States: 'idle' -> 'recording' -> 'transcribing' -> 'idle'.
    Toggle while 'transcribing' = cancel (result is discarded).
    """

    def __init__(
        self,
        state_callback: Callable[[str], None],
        language_getter: Callable[[], str | None],
        history_callback: Callable[[str], None],
        mode_getter: Callable[[], Mode],
        sounds_getter: Callable[[], bool],
        fit_getter: Callable[[], bool] = lambda: True,
    ) -> None:
        self._thread: threading.Thread | None = None
        # Per-worker events live on the worker; these instance attrs always
        # point at the *current* worker's events so toggle() can signal it.
        self._stop_event: threading.Event | None = None
        self._cancel_event: threading.Event | None = None
        # Bumped each time a new worker is spawned. A worker only mutates
        # shared UI state if its gen still matches -- prevents an abandoned
        # worker (e.g. a transcribe still running after a cancel + restart)
        # from stomping on the live worker's state and leaving the app
        # "stuck" with no event reference to interrupt it.
        self._generation = 0
        self._lock = threading.Lock()
        self._state = "idle"
        self._state_callback = state_callback
        self._language_getter = language_getter
        self._history_callback = history_callback
        self._mode_getter = mode_getter
        self._sounds_getter = sounds_getter
        self._fit_getter = fit_getter

    def _play(self, path: str) -> None:
        """Play a system sound only if the user opted in via the menu."""
        if self._sounds_getter():
            play_sound(path)

    @property
    def state(self) -> str:
        return self._state

    def toggle(self) -> None:
        with self._lock:
            if self._state == "recording":
                self._stop()
            elif self._state == "transcribing":
                self._cancel()
            else:
                self._start()

    def _emit(self, state: str) -> None:
        self._state = state
        try:
            self._state_callback(state)
        except Exception as e:  # noqa: BLE001
            print(f"[state] callback error: {e}", file=sys.stderr)

    def _start(self) -> None:
        self._generation += 1
        gen = self._generation
        stop_event = threading.Event()
        cancel_event = threading.Event()
        self._stop_event = stop_event
        self._cancel_event = cancel_event
        self._play(SOUND_START)
        print(f"[rec] Recording started (gen {gen}).")
        self._emit("recording")
        self._thread = threading.Thread(
            target=self._run,
            args=(gen, stop_event, cancel_event),
            daemon=True,
        )
        self._thread.start()

    def _stop(self) -> None:
        # If stop was already requested but state never returned to idle,
        # the worker is hung (audio.py's engine watchdog should normally
        # surface this as AudioEngineError first, but keep the belt to the
        # suspenders). Orphan it via generation bump and force idle so
        # the next hotkey press can start a fresh recording -- otherwise
        # every subsequent press just re-sets the same dead event and the
        # app looks unresponsive to the keyboard.
        if self._stop_event is None or self._stop_event.is_set():
            print("[rec] Worker not responding to stop; forcing reset to idle.")
            self._generation += 1
            self._stop_event = None
            self._cancel_event = None
            self._emit("idle")
            return
        print("[rec] Stop signal sent.")
        self._stop_event.set()

    def _cancel(self) -> None:
        print("[rec] Cancel during transcription.")
        if self._cancel_event is not None:
            self._cancel_event.set()
        self._play(SOUND_CANCEL)
        # UI goes back to idle immediately; the transcription thread keeps
        # running in the background but its result is discarded.
        self._emit("idle")

    def _run(
        self,
        gen: int,
        stop_event: threading.Event,
        cancel_event: threading.Event,
    ) -> None:
        # Each worker carries its own events + generation. If a newer worker
        # has been started (gen mismatch), this worker is "stale" and must
        # not mutate UI state nor paste its result.
        def is_stale() -> bool:
            return gen != self._generation

        try:
            try:
                audio = record_audio(
                    stop_event,
                    sample_rate=SAMPLE_RATE,
                    max_seconds=MAX_RECORDING_SECONDS,
                )
            except MicPermissionError as e:
                print(f"[rec] {e}", file=sys.stderr)
                if not is_stale():
                    rumps.notification(
                        "Dictate", "Microphone access denied", str(e)
                    )
                return
            except AudioEngineError as e:
                print(f"[rec] audio engine failure (gen {gen}): {e}", file=sys.stderr)
                return
            self._play(SOUND_STOP)
            if cancel_event.is_set() or is_stale():
                print(f"[rec] Cancelled before transcription (gen {gen}).")
                return
            duration = len(audio) / SAMPLE_RATE
            rms = float(np.sqrt(np.mean(audio**2))) if len(audio) else 0.0
            print(
                f"[rec] Recording ended ({duration:.1f}s, rms={rms:.6f}, "
                f"gen {gen}). Transcribing..."
            )
            if duration < 0.3:
                print("[rec] Too short, ignoring.")
                return
            # Digital silence (dead/virtual input device): Whisper would
            # hallucinate training-data phrases ("Untertitelung des ZDF").
            # Real speech, even quiet/distant, lands around rms 1e-2.
            if rms < 1e-5:
                print(
                    "[rec] Audio is silent -- mic delivered no signal "
                    "(wrong/dead input device or missing mic permission). "
                    "Skipping transcription.",
                    file=sys.stderr,
                )
                return
            audio, longest_run = keep_speech(audio)
            if len(audio) == 0:
                print(
                    "[gate] Nothing above the noise floor, skipping "
                    "transcription."
                )
                return
            if not is_stale():
                self._emit("transcribing")
            mode = self._mode_getter()
            # For Translate, force Whisper to auto-detect the source
            # language -- otherwise "Language=German + speak English"
            # produces garbled forced-German transcription before the
            # LLM ever sees it.
            lang = None if mode.id == "translate" else self._language_getter()
            raw = transcribe(audio, lang)
            if cancel_event.is_set() or is_stale():
                print(f"[rec] Result discarded (cancelled, gen {gen}): {raw!r}")
                return
            print(f"[text] (raw, gen {gen}) {raw!r}")
            said = drop_invented(raw, longest_run)
            if said != raw:
                print(
                    f"[filter] dropped invented text (longest speech run "
                    f"{longest_run:.2f}s): {raw[len(said):].strip()!r}"
                )
                raw = said
            fixed = _REPLACEMENTS.apply(raw)
            if fixed != raw:
                print(f"[replace] (gen {gen}) {fixed!r}")
                raw = fixed

            # Apply mode transform (Plain is a no-op)
            if raw and mode.id != "plain":
                print(f"[mode] applying {mode.id}")
                text = safe_transform(mode, raw)
                print(f"[mode] ({mode.id}) -> {text!r}")
            else:
                text = raw

            if cancel_event.is_set() or is_stale():
                print(f"[rec] Result discarded (cancelled post-mode, gen {gen}): {text!r}")
                return

            # Swiss German: ß is not used -- collapse to ss/SS. Applied last so
            # it catches both raw Whisper output and anything the LLM modes
            # produced (example prompts still contain "draußen", etc.).
            text = text.replace("ß", "ss").replace("ẞ", "SS")

            if text:
                # History keeps the text as said; the fit below belongs to
                # this one cursor position only.
                self._history_callback(text)
                if self._fit_getter():
                    field = read_focused_field()
                    if field is not None:
                        fitted = fit_insertion(text, field.before, field.after)
                        if fitted != text:
                            print(f"[fit] (gen {gen}) pasting as {fitted!r}")
                            text = fitted
                insert_text(text)
        except Exception as e:  # noqa: BLE001
            print(f"[rec] Error (gen {gen}): {e}", file=sys.stderr)
        finally:
            # Only emit idle if we are still the active worker. Stomping on
            # the live worker's state from a stale finally was the root cause
            # of the "stuck recording" bug.
            if not is_stale() and self._state != "idle":
                self._emit("idle")


# ============================================================================
# Hotkey listener
# ============================================================================

def _hotkey_spec() -> str:
    """Human-readable hotkey description (for log / status prints)."""
    parts: list[str] = []
    if Key.cmd in HOTKEY_MODIFIERS:
        parts.append("<cmd>")
    if Key.shift in HOTKEY_MODIFIERS:
        parts.append("<shift>")
    if Key.ctrl in HOTKEY_MODIFIERS:
        parts.append("<ctrl>")
    if Key.alt in HOTKEY_MODIFIERS:
        parts.append("<alt>")
    trigger_char = getattr(HOTKEY_TRIGGER, "char", None)
    if trigger_char is not None:
        parts.append(trigger_char)
    return "+".join(parts)


# macOS virtual key codes for common trigger characters. Stable across
# keyboard layouts -- vk is a physical-key identifier, not a character.
_MACOS_VK: dict[str, int] = {
    # Number row (also matches their shifted symbols on QWERTZ/QWERTY)
    "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22,
    "7": 26, "8": 28, "9": 25, "0": 29,
    # Common letters
    "a": 0, "b": 11, "c": 8, "d": 2, "e": 14, "f": 3, "g": 5, "h": 4,
    "i": 34, "j": 38, "k": 40, "l": 37, "m": 46, "n": 45, "o": 31,
    "p": 35, "q": 12, "r": 15, "s": 1, "t": 17, "u": 32, "v": 9,
    "w": 13, "x": 7, "y": 16, "z": 6,
    # Space / punctuation
    " ": 49, ".": 47, ",": 43,
}


def run_listener(dictation: Dictation) -> None:
    """Global hotkey listener with event suppression.

    Uses pynput's darwin_intercept (macOS-only Quartz hook) to both
    detect our hotkey AND suppress the event from reaching the focused
    app. Without suppression, the focused app receives ⌘⇧9 and, if it
    has no binding for it, macOS plays the system alert sound -- that's
    the "beep" users hear on every dictation trigger.

    Matching is by virtual-key-code + modifier mask, which is
    layout-independent (the physical "9" key has vk=25 on every
    US/DE/FR/etc. Mac keyboard). This also fixes the earlier German
    QWERTZ bug where Shift+9 produces "(" as char.
    """
    try:
        from Quartz import (  # type: ignore[import-not-found]
            CGEventGetIntegerValueField,
            CGEventGetFlags,
            kCGKeyboardEventKeycode,
            kCGEventFlagMaskCommand,
            kCGEventFlagMaskShift,
            kCGEventFlagMaskControl,
            kCGEventFlagMaskAlternate,
        )
    except ImportError as e:  # noqa: BLE001
        print(
            f"[hotkey] Quartz unavailable ({e}); hotkey will not be "
            "suppressed -- focused app may beep on every press.",
            file=sys.stderr,
        )
        _run_listener_fallback(dictation)
        return

    trigger_char = getattr(HOTKEY_TRIGGER, "char", None)
    trigger_vk = _MACOS_VK.get(trigger_char or "")
    if trigger_vk is None:
        print(
            f"[hotkey] no vk mapping for trigger {trigger_char!r}; "
            "falling back to char-based Listener (no suppression).",
            file=sys.stderr,
        )
        _run_listener_fallback(dictation)
        return

    # Build required + relevant modifier masks.
    required_flags = 0
    if Key.cmd in HOTKEY_MODIFIERS:
        required_flags |= kCGEventFlagMaskCommand
    if Key.shift in HOTKEY_MODIFIERS:
        required_flags |= kCGEventFlagMaskShift
    if Key.ctrl in HOTKEY_MODIFIERS:
        required_flags |= kCGEventFlagMaskControl
    if Key.alt in HOTKEY_MODIFIERS:
        required_flags |= kCGEventFlagMaskAlternate
    # Mask of ALL modifier bits we care about -- lets us require an
    # EXACT modifier match (extra modifiers like alt shouldn't trigger).
    modifier_mask = (
        kCGEventFlagMaskCommand
        | kCGEventFlagMaskShift
        | kCGEventFlagMaskControl
        | kCGEventFlagMaskAlternate
    )

    KEY_DOWN = 10  # kCGEventKeyDown
    KEY_UP = 11    # kCGEventKeyUp

    # Avoid firing repeatedly while the key is auto-repeating.
    hotkey_down = [False]

    trace = os.environ.get("DICTATE_KEY_TRACE") == "1"

    def darwin_intercept(event_type, event):
        try:
            keycode = CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode)
            flags = CGEventGetFlags(event)
            modifiers = flags & modifier_mask
            is_hotkey = (keycode == trigger_vk and modifiers == required_flags)
            if trace and event_type in (KEY_DOWN, KEY_UP):
                print(
                    f"[hotkey] type={event_type} vk={keycode} "
                    f"mods=0x{modifiers:x} hotkey={is_hotkey}",
                    file=sys.stderr,
                )
            if keycode == trigger_vk and event_type == KEY_UP:
                # Reset on ANY release of the trigger key, regardless of
                # which modifiers are still held. Matching the full combo
                # here would leave hotkey_down stuck when cmd/shift are
                # released before the key -- swallowing the next toggle.
                was_ours = hotkey_down[0]
                hotkey_down[0] = False
                if was_ours or modifiers == required_flags:
                    return None  # suppress our own key-up
            elif is_hotkey and event_type == KEY_DOWN:
                if not hotkey_down[0]:
                    hotkey_down[0] = True
                    print("[hotkey] combo detected, toggling dictation")
                    dictation.toggle()
                return None  # suppress -- don't propagate to focused app
        except Exception as e:  # noqa: BLE001
            print(f"[hotkey] intercept error: {e}", file=sys.stderr)
        return event

    spec = _hotkey_spec()
    print(f"[hotkey] listener starting (suppressing); waiting for {spec}")
    with Listener(darwin_intercept=darwin_intercept) as _listener:
        print("[hotkey] listener running")
        _listener.join()


def _run_listener_fallback(dictation: Dictation) -> None:
    """Listener without event suppression -- used only when Quartz isn't
    importable. Focused app will still receive the hotkey and may beep."""
    def on_activate() -> None:
        print("[hotkey] combo detected, toggling dictation")
        dictation.toggle()

    spec = _hotkey_spec()
    hotkey = HotKey(HotKey.parse(spec), on_activate)

    def for_canonical(handler):
        return lambda k: handler(listener.canonical(k))

    print(f"[hotkey] listener starting (fallback, no suppression); waiting for {spec}")
    with Listener(
        on_press=for_canonical(hotkey.press),
        on_release=for_canonical(hotkey.release),
    ) as listener:
        listener.join()


# ============================================================================
# Menubar app
# ============================================================================

def _hotkey_label() -> str:
    parts = []
    if Key.cmd in HOTKEY_MODIFIERS:
        parts.append("⌘")
    if Key.shift in HOTKEY_MODIFIERS:
        parts.append("⇧")
    if Key.ctrl in HOTKEY_MODIFIERS:
        parts.append("⌃")
    if Key.alt in HOTKEY_MODIFIERS:
        parts.append("⌥")
    parts.append(getattr(HOTKEY_TRIGGER, "char", str(HOTKEY_TRIGGER)))
    return "".join(parts)


def _truncate(text: str, max_len: int) -> str:
    text = text.replace("\n", " ").strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


class DictateApp(rumps.App):
    def __init__(self) -> None:
        # Title / icon are set in _apply_appearance().
        super().__init__(ICON_IDLE_EMOJI, quit_button=None)

        self._language: str | None = DEFAULT_LANGUAGE
        self._mode: Mode = MODES[0]  # Plain by default
        self._sounds_enabled: bool = False  # off by default (user preference)
        self._history: deque[str] = deque(maxlen=HISTORY_SIZE)
        self._use_png_icons = all(
            p.exists()
            for p in (ICON_IDLE_PNG, ICON_RECORDING_PNG, ICON_TRANSCRIBING_PNG)
        )

        # ---- Build menu ----
        # No key= attribute here: NSStatusItem menus only fire keyEquivalents
        # while the menu is open. The real global hotkey is ⌘⇧9 (pynput).
        # Surface it inline in the item title instead.
        self._toggle_item = rumps.MenuItem(
            f"Start recording  ({_hotkey_label()})",
            callback=self._on_toggle_clicked,
        )

        # History: fixed slots; we update title + callback on each new entry.
        self._history_menu = rumps.MenuItem("History")
        self._history_items: list[rumps.MenuItem] = []
        for _ in range(HISTORY_SIZE):
            item = rumps.MenuItem("—")
            self._history_items.append(item)
            self._history_menu.add(item)
        self._refresh_history_menu()

        # Language
        self._language_items: dict[str | None, rumps.MenuItem] = {}
        language_menu = rumps.MenuItem("Language")
        for label, code in AVAILABLE_LANGUAGES:
            item = rumps.MenuItem(
                label, callback=self._make_language_setter(code)
            )
            if code == self._language:
                item.state = 1
            self._language_items[code] = item
            language_menu.add(item)

        # Mode (post-processing)
        self._mode_items: dict[str, rumps.MenuItem] = {}
        mode_menu = rumps.MenuItem("Mode")
        for mode in MODES:
            item = rumps.MenuItem(
                mode.label, callback=self._make_mode_setter(mode)
            )
            if mode.id == self._mode.id:
                item.state = 1
            self._mode_items[mode.id] = item
            mode_menu.add(item)

        # Fit at cursor toggle
        self._fit_enabled: bool = True
        self._fit_item = rumps.MenuItem(
            "Fit text at cursor", callback=self._on_fit_toggle
        )
        self._fit_item.state = 1

        # Sounds toggle
        self._sounds_item = rumps.MenuItem(
            "Play sounds", callback=self._on_sounds_toggle
        )
        self._sounds_item.state = 1 if self._sounds_enabled else 0

        # Login Item (only if the launcher can service it)
        self._login_item: rumps.MenuItem | None = None
        initial_status = login_item_status()
        if initial_status != "unavailable":
            self._login_item = rumps.MenuItem(
                "Launch at login", callback=self._on_login_toggle
            )
            self._login_item.state = 1 if initial_status == "enabled" else 0

        # Assemble menu
        menu: list = [
            self._toggle_item,
            None,
            self._history_menu,
            mode_menu,
            language_menu,
            None,
            self._fit_item,
            self._sounds_item,
        ]
        if self._login_item is not None:
            menu += [self._login_item]
        menu += [
            rumps.MenuItem(
                "Reset permissions...", callback=self._on_reset_permissions
            )
        ]
        menu += [
            None,
            # The global hotkey is already shown in the toggle item; an info
            # row would be duplicate.
            rumps.MenuItem(f"Model: {MODEL.split('/')[-1]}"),
            None,
            rumps.MenuItem(
                "Quit", callback=self._on_quit_clicked, key="q"
            ),
        ]
        self.menu = menu

        # ---- Start dictation + listener ----
        self.dictation = Dictation(
            state_callback=self._on_state_change,
            language_getter=lambda: self._language,
            history_callback=self._add_to_history,
            mode_getter=lambda: self._mode,
            sounds_getter=lambda: self._sounds_enabled,
            fit_getter=lambda: self._fit_enabled,
        )
        self._listener_thread = threading.Thread(
            target=run_listener, args=(self.dictation,), daemon=True
        )
        self._listener_thread.start()

        # Apply initial appearance.
        self._apply_appearance("idle")

        # Preload the model in the background so the first real transcription
        # doesn't eat the MLX cold-start.
        self._preload_thread = threading.Thread(
            target=self._preload_model, daemon=True
        )
        self._preload_thread.start()

        print(f"[app] Menubar app started. Hotkey: {_hotkey_label()}")
        print(f"[app] Login item status: {initial_status}")
        print(f"[app] Icons: {'PNG' if self._use_png_icons else 'emoji'}")

        # Accessibility permission diagnostic -- needed to simulate ⌘V.
        # Without it, paste-after-transcription silently no-ops.
        ax = check_accessibility_permission()
        if ax is True:
            print("[permissions] Accessibility: granted (paste will work)")
        elif ax is False:
            print(
                "[permissions] Accessibility: MISSING -- paste will silently "
                "fail. Fix: System Settings > Privacy & Security > "
                "Accessibility (macOS 27: Device Control and Data Access), "
                "remove any stale Dictate entry, add Dictate.app, toggle on, "
                "restart app."
            )
        else:
            print("[permissions] Accessibility: unable to verify")

        # Input Monitoring diagnostic -- needed for the global hotkey
        # listener. Without it, key events come through stripped (vk=0)
        # and HotKey never matches.
        im = check_input_monitoring_permission()
        if im is True:
            print("[permissions] Input Monitoring: granted (hotkey will fire)")
        elif im is False:
            print(
                "[permissions] Input Monitoring: MISSING -- the global "
                "hotkey will silently not fire. Fix: System Settings > "
                "Privacy & Security > Input Monitoring, add Dictate.app, "
                "toggle on, restart app."
            )
        else:
            print("[permissions] Input Monitoring: unable to verify")

        # Microphone TCC diagnostic -- a denial yields silent zero-filled
        # recordings, never an error, so surface it explicitly.
        mic = mic_authorization_status()
        if mic == "authorized":
            print("[permissions] Microphone: granted (recording will work)")
        elif mic in ("denied", "restricted"):
            print(
                "[permissions] Microphone: MISSING -- recording would be "
                "silent. Fix: System Settings > Privacy & Security > "
                "Microphone, enable Dictate, restart app."
            )
        else:
            # not-determined: trigger the TCC prompt now so the first real
            # recording doesn't lose its opening seconds to the dialog.
            print("[permissions] Microphone: not determined -- requesting access...")
            threading.Thread(target=ensure_mic_access, daemon=True).start()

    # ---------- Appearance ----------

    def _apply_appearance(self, state: str) -> None:
        if self._use_png_icons:
            icon_path = {
                "recording": ICON_RECORDING_PNG,
                "transcribing": ICON_TRANSCRIBING_PNG,
            }.get(state, ICON_IDLE_PNG)
            # rumps: the icon property sets NSStatusItem.button.image as
            # template (auto Dark/Light).
            self.title = None
            self.icon = str(icon_path)
            self.template = True
        else:
            emoji = {
                "recording": ICON_RECORDING_EMOJI,
                "transcribing": ICON_TRANSCRIBING_EMOJI,
            }.get(state, ICON_IDLE_EMOJI)
            self.icon = None
            self.title = emoji

        hk = _hotkey_label()
        if state == "recording":
            self._toggle_item.title = f"Stop recording  ({hk})"
        elif state == "transcribing":
            self._toggle_item.title = f"Cancel  ({hk})"
        else:
            self._toggle_item.title = f"Start recording  ({hk})"

    def _on_state_change(self, state: str) -> None:
        # Called from the dictation worker and the hotkey listener thread.
        # AppKit must only be touched on the main thread: a status item
        # mutated off-main gets redrawn by that thread's implicit CATransaction
        # at thread exit, racing the main thread (SIGSEGV in
        # swift_release_dealloc, 30.10.2026).
        callAfter(self._apply_appearance, state)

    # ---------- Preload ----------

    def _preload_model(self) -> None:
        try:
            silence = np.zeros(SAMPLE_RATE, dtype=np.float32)
            transcribe(silence, self._language)
            print("[preload] Model loaded; first transcription will be fast.")
        except Exception as e:  # noqa: BLE001
            print(f"[preload] Error: {e}", file=sys.stderr)

    # ---------- Callbacks ----------

    def _on_toggle_clicked(self, _sender) -> None:
        self.dictation.toggle()

    def _on_quit_clicked(self, _sender) -> None:
        rumps.quit_application()

    def _make_language_setter(self, code: str | None):
        def handler(_sender) -> None:
            self._language = code
            for c, item in self._language_items.items():
                item.state = 1 if c == code else 0
            label = {"de": "German", "en": "English", None: "Auto"}.get(code, str(code))
            print(f"[lang] switched to {label} ({code!r})")
        return handler

    def _make_mode_setter(self, mode: Mode):
        def handler(_sender) -> None:
            self._mode = mode
            for mid, item in self._mode_items.items():
                item.state = 1 if mid == mode.id else 0
            print(f"[mode] switched to {mode.id}")
            # Kick off LLM warmup in the background on first switch to an
            # LLM-backed mode, so the next recording doesn't eat the cold
            # start (~8 s model load, or a ~5 GB download on first run).
            if mode.id != "plain":
                threading.Thread(target=preload_llm, daemon=True).start()
        return handler

    def _on_fit_toggle(self, sender) -> None:
        self._fit_enabled = sender.state == 0  # currently off -> turn on
        sender.state = 1 if self._fit_enabled else 0
        print(f"[fit] {'enabled' if self._fit_enabled else 'disabled'}")

    def _on_sounds_toggle(self, sender) -> None:
        self._sounds_enabled = sender.state == 0  # currently off -> turn on
        sender.state = 1 if self._sounds_enabled else 0
        print(f"[sounds] {'enabled' if self._sounds_enabled else 'disabled'}")

    def _on_login_toggle(self, sender) -> None:
        assert self._login_item is not None
        enable = sender.state == 0  # currently off -> turn on
        ok, err = set_login_item(enable)
        if ok:
            sender.state = 1 if enable else 0
            print(f"[loginitem] {'enabled' if enable else 'disabled'}")
        else:
            print(f"[loginitem] failed: {err}", file=sys.stderr)
            rumps.alert(
                title="Launch at login",
                message=f"Could not {'enable' if enable else 'disable'} login item:\n{err}",
            )

    def _on_reset_permissions(self, _sender) -> None:
        panes = ", ".join(pane for _, pane in TCC_SERVICES)
        if not rumps.alert(
            title="Reset permissions",
            message=(
                f"This removes Dictate from {panes}. Hotkey, paste and "
                "recording stop working until you add Dictate.app again in "
                "each pane and restart it.\n\nUse it after a rebuild or a "
                "move, when an entry looks enabled but does nothing."
            ),
            ok="Reset",
            cancel="Cancel",
        ):
            return
        failed = reset_permissions()
        subprocess.Popen([
            "open",
            "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent",
        ])
        rumps.alert(
            title="Reset permissions",
            message=(
                (f"Reset failed for: {', '.join(failed)}. See the log.\n\n" if failed else "")
                + f"Now add Dictate.app in {panes} (System Settings > "
                "Privacy & Security), toggle it on, then quit and reopen "
                "Dictate."
            ),
        )

    # ---------- History ----------

    def _add_to_history(self, text: str) -> None:
        # Called from the dictation worker; menu items are AppKit objects,
        # see _on_state_change.
        callAfter(self._add_to_history_main, text)

    def _add_to_history_main(self, text: str) -> None:
        self._history.appendleft(text)
        self._refresh_history_menu()

    def _refresh_history_menu(self) -> None:
        for i, item in enumerate(self._history_items):
            if i < len(self._history):
                entry = self._history[i]
                item.title = _truncate(entry, 60)
                item.set_callback(self._make_history_copier(entry))
            else:
                item.title = "—" if i == 0 else ""
                item.set_callback(None)
        # Informative line when the history is empty.
        if len(self._history) == 0:
            self._history_items[0].title = "(empty)"

    def _make_history_copier(self, text: str):
        """History click = copy to clipboard only. User then presses ⌘V
        wherever they want. This is simpler and safer than auto-paste
        (which depends on the focused app and TCC Accessibility)."""
        def handler(_sender) -> None:
            _clipboard_write(text)
            print(f"[history] copied to clipboard: {text!r}")
        return handler


# ============================================================================
# CLI
# ============================================================================

def warmup_download() -> None:
    print(f"Downloading model {MODEL} (~1.5 GB on first run)...")
    silence = np.zeros(SAMPLE_RATE, dtype=np.float32)
    text = transcribe(silence, DEFAULT_LANGUAGE, use_vocabulary=False)
    print(f"Model ready. (silence -> {text!r})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Local Whisper dictation for macOS")
    parser.add_argument(
        "--download",
        action="store_true",
        help="Download the model and exit (one-off warmup).",
    )
    args = parser.parse_args()

    if args.download:
        warmup_download()
        return

    DictateApp().run()


if __name__ == "__main__":
    main()
