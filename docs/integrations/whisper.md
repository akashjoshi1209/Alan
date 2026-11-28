# Voice input (whisper-flow)

Alan can be asked by ear. Start the speech sidecar with
`scripts\whisper-serve.ps1`, run `.\Alan.cmd voice`, speak a question, and the
answer comes back through the same pipeline a typed `ask` would use.

The transcriber is [whisper-flow](https://github.com/dimastatz/whisper-flow) —
a real-time transcription service built on OpenAI Whisper — pinned and run
locally. **Nothing is sent anywhere**: the model is the bundled `tiny.en`
(~72 MB), the server binds loopback only, and there is no cloud key in the
path.

## Layout

| Piece | Where | Why there |
|---|---|---|
| Service source | `vendor\whisper-flow` (git-ignored, pinned) | Same rule as `vendor\ECC`: a third-party tree is read, not merged |
| Environment | `env\whisper\python` | torch + PyAudio + openai-whisper stay out of the main env; the `._pth` has Alan's `src` stripped, so it cannot `import alan` |
| Server script | `scripts\whisper-serve.ps1` | foreground launcher on 8181; accepts only `-Port` |
| Sidecar env | `env\whisper\python` | restored with the install; there is no setup script in `scripts\` |
| Push-to-talk client | `src\whisper_recorder.py` | standalone, because the *sidecar* interpreter runs it |
| Alan glue | `src\alan/voice.py`, the `voice` command in `cli.py` | readiness, command shape, transcript handoff |

Ports: **8181** here · cognee 8012 · browser 8022 · Ollama 11435. No overlap.

## Setup (once)

```powershell
git clone https://github.com/dimastatz/whisper-flow.git vendor\whisper-flow
# Restore env\whisper\python from the install bundle. No setup script ships
# in scripts\ — scripts\whisper-serve.ps1 fails loudly when it is absent.
# Place the chosen *.pt model in vendor\whisper-flow\whisperflow\models.
```

Models live under `vendor\whisper-flow\whisperflow\models`, which is
git-ignored with the rest of `vendor\` — they stay on the machine, never in
the repo. `tiny.en` is already there (it ships inside the package). `GET
/ready` lists the models the running sidecar can actually serve.

Then turn it on in `config\settings.toml` (`[voice] enabled = true` — off in
code, on in this install, like ECC).

## Use

```powershell
scripts\whisper-serve.ps1                   # terminal 1: start/restart, leave running
.\Alan.cmd voice                            # terminal 2: listen, then ask
.\Alan.cmd voice --transcribe-only          # transcript only; do not ask
.\Alan.cmd voice --prompt "getUserById getId"        # bias spelling this turn
```

Recording is push-to-talk in one breath: speak, then pause. Partials appear as
you go; the turn ends after `[voice] silence_ms` of quiet (default 1.2 s), or
at `[voice] max_seconds` (default 60 s) no matter what.

Lifecycle: `scripts\whisper-serve.ps1` starts (or restarts) the sidecar on port
8181 and waits in the foreground. It accepts only `-Port`; it has **no**
`-Status` or `-Stop` modes. Press Ctrl+C in that terminal, or close it, to stop
the launcher and its sidecar. The desktop starts the sidecar lazily on the first
mic press; the CLI needs it started explicitly.

## Models

whisper-flow serves any `*.pt` in `vendor\whisper-flow\whisperflow\models`
(`GET /ready` lists them); `[voice] model` picks one, and the sidecar preloads
that one at startup. Both measured on this machine (4 GB RAM, CPU-only):

| Model | On disk | Languages | RAM once loaded | 4 s of speech |
|---|---|---|---|---|
| `tiny.en.pt` | 72 MB | English only | ~150 MB | 3.3 s |
| `small.pt` | 461 MB | 99 (auto-detects) | ~930 MB | 12.8 s |

`small.pt` is what `config\settings.toml` selects. It is noticeably better on
names and noise, at about 4× the transcription time and a **70 s one-time load
when the sidecar starts** (this box has 3.9 GB of RAM total; expect ~380 MB left
after both are loaded). The recorder's model-aware final drain waits for the
slower finalisation, so the result is not cut off. `tiny.en.pt` is the faster
English-only alternative; `base.pt` is the middle ground. To change models,
place another `*.pt` in `vendor\whisper-flow\whisperflow\models`, set
`[voice] model`, and restart the sidecar.

## Settings

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` in code, `true` here | `alan voice` refuses without it |
| `base_url` | `http://127.0.0.1:8181` | loopback only |
| `model` | `small.pt` | must be in `GET /ready`'s `models`; the sidecar preloads this one at startup |
| `language` | empty | empty = auto-detect (needs a multilingual model); set `en`, `hi`, ... to force |
| `prompt` | empty | vocabulary hint (Whisper's `initial_prompt`) |
| `silence_ms` | `1200` | end of a turn, once speech has been heard (clamped 200–10000) |
| `max_seconds` | `60.0` | hard stop (clamped 5–600) |
| `threshold` | `500` | peak PCM amplitude counting as speech; raise it in a noisy room |

## How it fits Alan's rules

- **The transcript is plain text and enters the ordinary pipeline** — same
  memory, same permission gate, same verified reporting. Voice grants nothing.
- **A protocol mismatch refuses to record.** `/ready` reports
  `protocol_version`; the client speaks v1 and says so rather than failing
  later as silence.
- **Partials never become the answer.** Whisper-flow's partials replace each
  other and carry committed prefixes, so the transcript is assembled from
  finals only.
- **The mic is opened last.** Sidecar reachability and client installation are
  checked first, so "not started" never reads as "no microphone".

## Troubleshooting

| Symptom | Fix |
|---|---|
| `whisper sidecar not reachable` | Start `scripts\whisper-serve.ps1` in another terminal, then rerun `.\Alan.cmd voice` |
| First start is slow | By design: the sidecar preloads `[voice] model` before it reports ready, so the cold load (~70 s for `small` on this box) happens once per start, not on your first question. `GET /ready` reports the real protocol and loaded models |
| `the sidecar interpreter is missing` | Restore `env\whisper\python` from the install bundle, then run `scripts\whisper-serve.ps1` |
| `no microphone` | Windows has no default input device, or the app lacks microphone permission |
| Records but hears nothing | The mic is not picking up the room. Raise/lower `[voice] threshold`, or check the Windows input level for the device |
| Slow or laggy partials | `small` is ~4× slower than `tiny.en` on this machine (measured: 12.8 s to transcribe 4 s of speech vs 3.3 s). Trade accuracy for speed with `base`, or accept the delay — push-to-talk records first, so it costs wait, not words |
| Gibberish or half sentences | Place a larger `*.pt` (e.g. `medium.pt`) in `vendor\whisper-flow\whisperflow\models`, point `[voice] model` at it and restart the sidecar; a `[voice] prompt` with your names and jargon also helps |
| Wrong language | Auto-detect chose badly on a short phrase: set `[voice] language` (`en`, `hi`, ...) and restart. A `.en` model ignores language entirely — it cannot do other languages at all |

## Verified

On this machine (2026-10-10), against the running sidecar:

- **Transcription is correct.** Windows SAPI speech ("Hello Alan. What time is
  it in Tokyo?") converted to 16 kHz mono int16 and posted to
  `/transcribe_pcm_chunk` came back as exactly that sentence.
- **The STT model is correct on both models.** The same SAPI clip posted to
  `/transcribe_pcm_chunk` came back as exactly `"Hello Alan. What time is it in
  Tokyo?"` under `tiny.en.pt` *and* `small.pt` — and the multilingual model
  auto-detected `language: "en"` with no language hint given.
- **The microphone path runs.** The client opened the default input device,
  streamed for the configured window, endpointed and exited cleanly; a silent
  room yields an empty transcript and `heard nothing`, never a hang.
- **The pipeline runs.** `.\Alan.cmd voice --transcribe-only` went from settings
  to readiness probe to recording to exit 0 with no side effects.

What has *not* been verified here is a human voice in this room: played-back
speech was not audible to this machine's microphone (idle noise measured at
peak 2488 / rms 16, so the capture chain is live — the capsule simply does not
hear the speakers). Speak into it once and watch the partials; that is the
test that matters.

## Speech output

Speech *out* is a separate sidecar and is documented in
`docs/integrations/tts.md`; voice input does not depend on it.
