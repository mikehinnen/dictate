# dictate: local Whisper dictation for macOS

Menubar app for speech-to-text, running 100% locally on Apple Silicon.
No cloud service, no API key, just your microphone and MLX-Whisper.

## Usage

Double-click `Dictate.app` → 🎤 icon appears in the menu bar (top right).

| Action | How |
|---|---|
| Start/stop recording | Hotkey `⌘⇧9` **or** click 🎤 → "Start recording" |
| Cancel transcription | Press the hotkey again while ⏳ is running, result is discarded |
| Pick a post-processing mode | 🎤 → "Mode" → Plain / Translate |
| Switch language | 🎤 → "Language" → German / English / Auto-detect |
| Copy a past transcription | 🎤 → "History" → click entry (text is put on the clipboard) |
| Fit the text to where the cursor is | 🎤 → "Fit text at cursor" (on by default) |
| Toggle start/stop sounds | 🎤 → "Play sounds" (off by default) |
| Launch at login | 🎤 → "Launch at login" (checkbox) |
| Clear stale permission entries | 🎤 → "Reset permissions..." (after a rebuild or a move, then re-add the app) |
| See state | Icon: 🎤 idle · 🔴 recording · ⏳ transcribing |
| Quit | 🎤 → "Quit" (or `⌘Q` while the menu is open) |

After each live transcription the text is pasted into the focused window via
`⌘V`. Example flow in TextEdit: place cursor → `⌘⇧9` → speak → `⌘⇧9` → text
appears.

With **Fit text at cursor** on, the edges of a dictation follow the text
around the cursor: a space where two words would touch, a capital at the
start of a sentence, `und dann` instead of `Und dann` mid-sentence, and no
final period when the sentence goes on after the cursor. For that the app
reads up to 200 characters before and 50 after the cursor through the
Accessibility permission it already has. That text is used for the fit and
then dropped, it is neither logged nor stored. Password fields and terminals
are never read, and in apps that do not expose their text (most Electron
apps) the dictation is pasted as is.

**History entries don't auto-paste**: clicking them just copies the text to
the clipboard so you can `⌘V` it wherever you want.

## Modes (post-processing)

Between Whisper's raw transcription and the paste, you can apply a
transformation. Pick one under 🎤 → "Mode":

| Mode | What it does | Backend |
|---|---|---|
| **Plain** | Paste the raw transcription (default). | none |
| **Translate** | Translate whatever you dictate (German / Swiss German / English / …) into English. Forces Whisper into auto-detect so you can speak a different language than the menu's Language setting. | Local LLM |

The LLM used by Translate is `mlx-community/gemma-4-e4b-it-4bit`
(~5 GB, runs on Apple Silicon via MLX). It **downloads lazily on first
use**, on a background thread, into the HuggingFace cache
(`~/.cache/huggingface/hub/`). The download runs outside `MLX_LOCK`, so
dictation in Plain mode keeps working while it fetches; only Translate
waits for it. After that it's ~0.5–1 s per transformation.
Plain never touches the LLM.

Switching to Translate kicks off a **background preload** of the LLM,
so the first recording in that mode no longer eats the cold start
once the model is cached.

Everything is offline, no cloud calls for any mode.

### Swiss spelling (ß → ss)

All output is post-processed to replace `ß` / `ẞ` with `ss` / `SS`
(Swiss German convention). This applies to every mode, including Plain,
so Whisper's standard-German `draußen` becomes `draussen` before it
hits the clipboard.

## Privacy: what runs where

Nothing about your audio or text ever leaves the machine during use.

| Step | Where it runs | Uses network? |
|---|---|---|
| Microphone capture → audio buffer | Local (CoreAudio) | No |
| Audio → text (Whisper transcription) | Local (MLX, Apple Silicon) | No |
| Text → text (Plain mode) | No processing at all | No |
| Text → text (Translate mode) | Local LLM (MLX, Apple Silicon) | No |
| Text around the cursor → fit (optional) | Local (Accessibility API), not logged or stored | No |
| Text → focused app (paste via `⌘V`) | Local (pynput → Quartz) | No |

**The only network activity is one-time downloads** of the two models
from HuggingFace, cached locally afterwards:

| Model | Size | Downloaded when | Cache location |
|---|---|---|---|
| Whisper (`whisper-large-v3-turbo-german-f16`) | ~1.5 GB | Setup (`--download`) or first recording | `~/.cache/huggingface/hub/models--mlx-community--whisper-*` |
| LLM (`gemma-4-e4b-it-4bit`) | ~5 GB | First use of Translate | `~/.cache/huggingface/hub/models--mlx-community--gemma-4-*` |

After both are cached, you can cut the network entirely and the app
keeps working. Quick proof: toggle Wi-Fi off, dictate something, use
any mode, all good. Watchable with `lsof -i -p $(pgrep -f dictate.py)`
if you're paranoid.

## First-time setup

```sh
uv sync                                      # install dependencies
uv run python dictate.py --download          # download Whisper model (~1.5 GB)
bash launcher/build.sh                       # compile the Swift launcher
open Dictate.app                             # first launch
```

The **Swift launcher** (`launcher/Dictate.swift`) is a tiny native binary
that lives at `Dictate.app/Contents/MacOS/Dictate`. It spawns `uv run python
dictate.py` as a child process. This matters for macOS TCC: a shell script as
the bundle executable would lose bundle identity on every `exec`, and the
Permissions panes would list `uv` or `python` instead of `Dictate`. A native
binary preserves the identity.

The binary is **not committed** (see `.gitignore`), so every checkout must run
`bash launcher/build.sh` once. Run the same command after editing
`Dictate.swift`.

## macOS permissions (one-time)

On first keystroke / first recording, macOS asks for three permissions. They
bind to **Dictate.app**, *not* to the Terminal.

| Permission | Why | When prompted |
|---|---|---|
| **Microphone** | Audio capture | First recording |
| **Accessibility** (macOS 27: *Device Control and Data Access*) | Simulate `⌘V` | First paste |
| **Input Monitoring** | Global hotkey | First launch |

Direct links to the settings panes:
```sh
open "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"
open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
open "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"
```

In each pane: `+` → pick `Dictate.app` from the project folder → toggle on.
Then fully quit the app (menu → Quit) and reopen it.

### If you move or rename the project folder

TCC permissions on **unsigned** apps are path-bound. Moving or renaming the
`.app` (or any parent folder) invalidates the grants silently: macOS keeps
the stale entry, doesn't re-prompt, and the app just silently lacks the
permission. Symptom: the hotkey stops firing, or `⌘V` no longer simulates.

Fix: in each of the three panes above, select the stale `Dictate` entry, hit
`−`, then `+` to re-add it from the new path and toggle it on. Restart the
app once afterwards.

## Customization

Constants at the top of `dictate.py`:

| Constant | Default | Notes |
|---|---|---|
| `MODEL` | `mlx-community/whisper-large-v3-turbo-german-f16` | try `whisper-large-v3-turbo` (multilingual), `whisper-large-v3-mlx` (slower, more accurate), `whisper-medium-mlx`, `whisper-small-mlx` |
| `DEFAULT_LANGUAGE` | `"de"` | `"en"`, `None` (auto), also switchable at runtime via menu |
| `VOCABULARY` | domain terms (ZHAW, Catalyst, PoE, Hyrox, ...) | fed to Whisper as `initial_prompt` so it spells them right; keep it a short term list, see below |
| `REPLACEMENTS` | `Heirox` → `Hyrox`, `PAYOE` → `PoE` | fixed rewrites after transcription, for mishearings that keep coming back; works on the whole recording, not just the first 30 s |
| `COMPRESSION_RATIO_MAX` | `2.4` | segments above it are repetition loops and get dropped |
| `GATE_*` | see `dictate.py` | energy gate: only speech above the recording's noise floor reaches Whisper |
| `MAX_RECORDING_SECONDS` | `120` | arbitrary |
| `HISTORY_SIZE` | `5` | how many history entries to keep |
| `HOTKEY_MODIFIERS` | `{Key.cmd, Key.shift}` | `⌘`+`⇧` is the most robust combo on macOS |
| `HOTKEY_TRIGGER` | `KeyCode.from_char("9")` | any letter/digit |
| `PASTE_DELAY_BEFORE` / `PASTE_DELAY_AFTER` | `0.05` / `0.40` | seconds around the simulated `⌘V`; raise `AFTER` if slow apps (Slack, Notion) drop the paste |
| `SOUND_START` / `SOUND_STOP` / `SOUND_CANCEL` | `Tink` / `Pop` / `Funk` | any `/System/Library/Sounds/*.aiff`; only played when "Play sounds" is on |

`LLM_MODEL` lives in `modes.py`, not here.

#### `VOCABULARY`

Whisper reads `initial_prompt` as text that preceded the audio, so listing the
words it keeps getting wrong ("Exel" for Access, "Heirox" for Hyrox) pulls the
decoder towards the right spelling. Two rules when you edit the list:

- **Bare terms, no sentences.** A sentence-shaped prompt gets continued into
  the transcript when the audio has no speech in it. A comma-separated term
  list gives it nothing to continue.
- **Keep it short.** The prompt window is 224 tokens and the tail is dropped
  silently. The shipped list is ~113 tokens, so there is room, but not much.

Only add words Whisper actually gets wrong: every entry costs window budget and
biases a little towards itself. Run with `DICTATE_NO_VOCAB=1` to transcribe
without the bias and compare.

### Custom menubar icon (optional)

Drop three PNGs into `Dictate.app/Contents/Resources/` and the app will use
them as template images (auto-adapt to Dark/Light mode):

- `menubar-idle.png`
- `menubar-recording.png`
- `menubar-transcribing.png`

Recommended: 22×22 or 44×44 PNG, black on transparent, alpha channel defines
the shape. macOS inverts them automatically in Dark mode.

## Updates & maintenance

Nothing auto-updates. Everything is pinned and explicit. The
trade-off: no surprises, but you decide when to refresh.

### Models (Whisper + LLM)

HuggingFace-hub caches the first-downloaded snapshot and reuses it
forever. To force-refresh:

```sh
rm -rf ~/.cache/huggingface/hub/models--mlx-community--whisper-large-v3-turbo-german-f16
rm -rf ~/.cache/huggingface/hub/models--mlx-community--gemma-4-e4b-it-4bit
```

The next app launch (Whisper) / mode use (LLM) re-downloads. Rarely
needed, the published weights for these specific model IDs change only
on major fixes.

**Switching to a different model** is just a constant change:

```python
# dictate.py
MODEL = "mlx-community/whisper-large-v3-mlx"   # full decoder, slower

# modes.py
LLM_MODEL = "mlx-community/gemma-4-e2b-it-4bit"  # smaller, faster
```

Gemma 4 and Qwen3.x think by default and would paste their reasoning;
`run_llm` passes `enable_thinking=False` to the chat template, which
templates without that flag ignore.

Any `mlx-community/*` model on HuggingFace works. Bigger models →
better output but more RAM + slower inference + larger download.

### Python dependencies

`uv.lock` pins every transitive dep for reproducible builds. Refresh:

```sh
uv sync --upgrade                # bump every package to the newest
                                 # version that still satisfies
                                 # pyproject.toml's constraints
uv add mlx-lm@latest             # or bump one specific package
```

Review the resulting `uv.lock` diff before committing.

### The app itself

Standard git workflow, nothing special:

```sh
cd /Users/hinn/workspace/personal/tools/dictate
git pull
uv sync                          # in case pyproject.toml changed
bash launcher/build.sh           # ONLY if launcher/Dictate.swift changed
```

**Heads-up on the Swift rebuild:** it produces a binary with a new
cdhash, and for unsigned apps macOS TCC treats that as a new identity, so
your Input Monitoring / Accessibility / Microphone grants will silently
stop applying. See *Troubleshooting* below for the re-add recipe.

## Logs

`Dictate.app` writes to `~/Library/Logs/Dictate.log`. Live tail:

```sh
tail -f ~/Library/Logs/Dictate.log
```

Or open `Console.app`.

## Troubleshooting

- **Icon doesn't appear** → check the log (`tail -50 ~/Library/Logs/Dictate.log`).
  Most common cause: `uv` isn't in `~/.local/bin`, `/opt/homebrew/bin`, or
  `/usr/local/bin`. Add your path to `uvCandidates` in `launcher/Dictate.swift`
  and re-run `bash launcher/build.sh`.
- **Hotkey doesn't fire** → check *Input Monitoring*; `Dictate.app` must be
  in the list and toggled on. Restart the app after granting. If the folder
  was moved or renamed, see *"If you move or rename the project folder"*.
  If the menubar Start/Stop still works, it is Secure Input instead, see the
  bullet further down.
- **`⌘V` doesn't paste after transcription** → *Accessibility* permission (macOS 27: *Device Control and Data Access*)
  missing (see above). If it still fails in slow apps (Slack, Notion),
  increase `PASTE_DELAY_AFTER` in `dictate.py`.
- **Wrong German words in the transcript** → if it is domain vocabulary
  (product names, jargon), add it to `VOCABULARY` in `dictate.py`. If the
  same mishearing keeps coming back anyway, add a rule to `REPLACEMENTS`. Otherwise
  switch `MODEL` to `mlx-community/whisper-large-v3-mlx`
  (full decoder: more accurate, several times slower).
- **Transcript reads like a list of the vocabulary terms** → that is the
  `initial_prompt` being continued, which means the audio carried no speech
  (check the `rms=` value in the log: room noise sits around 0.002, speech
  around 0.01). The energy gate should cut such stretches out: look at the
  `[gate]` line for that recording. If it kept noise as speech, see the
  `GATE_*` constants. Confirm with `DICTATE_NO_VOCAB=1`.
- **Start or end of a quiet sentence missing** → the energy gate clipped it.
  Raise `GATE_PAD_SECONDS` or lower `GATE_FLOOR_FACTOR` in `dictate.py`.
- **First transcription after startup is fast** → the model is preloaded in
  the background; look for `[preload] Model loaded` in the log.
- **Clear the model cache** → `rm -rf ~/.cache/huggingface/hub/models--mlx-community--whisper-*`
- **"Launch at login" doesn't work** → requires macOS 13+. Check status from
  the terminal: `./Dictate.app/Contents/MacOS/Dictate --login-item-status`.
- **Permissions panes list "uv" or "python" instead of "Dictate"** → old
  shell-script launcher still in the bundle. Fix: `bash launcher/build.sh`,
  then remove the stale entries from the three permission panes (select +
  `−`), restart `Dictate.app`.
- **Hotkey or paste stopped working after `bash launcher/build.sh`** →
  rebuilding produces a Mach-O with a fresh cdhash, so TCC considers the
  grant stale. The "Dictate" entry in Input Monitoring / Accessibility
  may still look present and toggled on but be non-functional. The rebuild
  also drops the login item; re-enable it from the Dictate menu. Fix: remove the entry
  (`−`), re-add the current `Dictate.app` (`+`), toggle on, restart the
  app. Shortcut for the removal: 🎤 → "Reset permissions..." runs
  `tccutil reset` for `ListenEvent`, `Accessibility` and `Microphone` on
  `ch.hinn.dictate` and opens the Privacy pane; the re-add stays manual.
- **App log shows `[permissions] Accessibility: MISSING` or `Input
  Monitoring: MISSING`** → exact fix the log describes. Both are
  separate TCC categories; granting one does not grant the other.
- **Transcription is always "Vielen Dank.", "Untertitelung des ZDF" or
  "Untertitel von der Amara.org-Community"** → Whisper hallucinates
  training-data phrases when it gets silence. Known credits are filtered out
  of the transcript (`CREDITS` in `textrules.py`, logged as `[filter]`), so
  seeing one means a new variant: add it there. The cause is still that the
  microphone delivered nothing, so the fix is on the audio side, not in how
  you speak.
  Check the log: every recording logs `recording from: <device>` and
  `rms=`. Real speech, even quiet, lands around `rms 1e-2`. Below `1e-5`
  the app now refuses to transcribe and logs why, so a fresh occurrence
  points at a wrong or dead input device (Teams virtual audio, an iPhone
  continuity mic that went away, a USB webcam) or at a missing microphone
  grant. Pick the right input in System Settings > Sound and record again.
  One cause is invisible in System Settings: the input can be muted at the
  **CoreAudio device level** (`kAudioDevicePropertyMute`), while the input
  *volume* slider still reads normal. A Logitech mute key does this, and Logi
  Options+ shows a small red mic-with-a-slash overlay near the menubar as the
  only hint. Press the mute key again to clear it.
- **Hotkey beeps or does nothing, but the menubar Start/Stop still works**
  → macOS **Secure Input** is active: some process has locked the keyboard
  and no other app sees key events. Find the holder:
  ```sh
  ioreg -l -w 0 | grep kCGSSessionSecureInputPID
  ps -p <pid>
  ```
  No output from the first command means nothing holds Secure Input, so look
  elsewhere. A non-zero PID is the culprit.
  Seen so far: Terminal with *Secure Keyboard Entry* enabled (uncheck it in
  the Terminal menu), and `loginwindow` holding it since boot, which is a
  wedged Jamf Connect login window. The latter clears with
  `sudo killall loginwindow` (logs the GUI session out, so save first).

## Terminal mode (fallback / debugging)

If the .app route acts up, the direct path still works:

```sh
uv run python dictate.py
```

Permissions then bind to the Terminal binary instead of `Dictate.app`. The
"Launch at login" menu item is disabled in this mode because `SMAppService`
needs bundle context.

## Limits

- Recordings are capped at 120 s (`MAX_RECORDING_SECONDS`).
- Cancel-during-transcription is *best effort*: MLX can't be stopped
  mid-flight; the result is simply discarded.
- When pasting, the clipboard is briefly overwritten and then restored with
  everything it held (text, rich text, images). If you copy something during
  that moment, your copy stays. The dictation is marked so clipboard history
  tools skip it.
- The history is in-memory only; it's empty after each app restart.

## License

MIT, see [`LICENSE`](LICENSE). Code ported from other projects is listed in
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
