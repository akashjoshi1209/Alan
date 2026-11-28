# Composition Brief — Alan Self-Brag Video

## Overview
A polished, careful launch video for Alan — the personal assistant that lives on your machine and asks before it acts. Brand personality: earnest, careful, verified-on-disk. The video is *about* careful — practicing what Alan preaches.

## Visual Identity
- **Teal accent:** Python 3.12 `#3776AB` (from Alan badges)
- **Background:** Warm cream/terminal-black contrast (decision: cream to stay postable, not terminal-dark)
- **Display font:** System-ui/monospace for `you>` prompt; system sans-serif for badges
- **Key visual element:** The 5-badge row + permission gate interaction

## Scene Sketch

### Scene 1 — Hook (0.0s–2.5s)
- **Visual:** The `you>` prompt fades in against cream background. Below it, the 5-badge row appears: Python, Platform, Offline-first, Memory, License — each in their Shield.io teal/white.
- **On-screen text (0.8s settled):**
  > Alan: The personal assistant that asks before it acts.
- **Audio:** Soft keyboard click + whoosh synced to badge row reveal.

### Scene 2 — Reveal (2.5s–5.5s)
- **Visual:** The 5-badge row is fully visible. The "offline-first" badge pulses once in teal (`#3776AB`). The `you>` prompt shifts slightly to indicate interactivity.
- **Callout:** Brief fade-in on the "asks before it acts" philosophy line (from README: "It asks before it told it, works while you're away, asks before it touches anything...")
- **Duration:** 3.0s
- **Audio:** Light synth pad enters, arpeggiated figures matching the badge row spacing.

### Scene 3 — Highlights (5.5s–13.0s)
- **Scene A (5.5s–8.5s): The Permission Gate**
  - Visual: The permission modal slides in from right: "Are you sure you want Alan to touch [target]?" with Allow/Cancel buttons.
  - On-screen: "Verified on disk" checkmark appears after the user would click Allow.
  - Audio: The "question mark" ding — the distinct SFX of a permission being asked.
  
- **Scene B (8.5s–12.0s): The `/memory` Flow**
  - Visual: User types `/memory ingest "I had pizza for lunch"` at the `you>` prompt. Alan confirms: "Stored in memory." Then user types `/recall pizza` and Alan replies: "Gotcha, it was pepperoni too."
  - On-screen text: "Facts stay. Episodes fade."
  - Audio: Two-note voice-leading motif — ascending for store, descending for recall.

- **Scene C (12.0s–13.0s): The `alan doctor` Screen**
  - Visual: The doctor status screen snapshot: ✔ models, ✔ memory, ✔ internet, ✔ voice (ready), • agents, • tools.
  - On-screen: Brief highlight of the checkmark pattern.
  - Audio:.resolve to final chord fragment.

### Scene 4 — Outro (13.0s–17.5s)
- **Visual:** The 5-badge row free-fames. The video title card slides up from bottom: "Alan by latent spaces."
- **On-screen text (1.2s settled):**
  > Alan: The personal assistant that asks before it acts.
- **Audio:** Music resolves to soft chord, gentle fade-out. The "question mark" ding one more time as the logo hit.

---

## Audio Spec
- **Music:** Minimal keyboard-pad bed in A minor, ~70 BPM, 4/4 time. Sparse — only hits on scene transitions.
- **SFX:**
  - Whoosh (hook → reveal, 0.3s after badge row start)
  - Tick (permission gate open, 1 total)
  - Two-note motif (store/recall, ascending then descending)
  - Question-mark ding (permission SFX, 3 total: hook, gate, logo)
- **Mix:** Effects sit softly under music; everything on one beat grid from frame 0. Nothing harsh or spiky.

## Output Specifications
- **Format:** landscape 1920×1080, 30fps
- **Duration:** ~17.5 seconds
- **Output directory:** `brag-output-2026-11-11-171105/`
- **Video:** `brag.mp4` with poster frame baked as frame 0
- **Poster image:** `brag.jpg` (strongest settled frame: the 5-badge row)
- **Share copy:** `share-copy.txt`

## Deliverables Checklist
- [x] Scene durations sum to ~17.5s (Hook: 2.5s, Reveal: 3.0s, Highlights: 7.5s, Outro: 4.5s)
- [x] Visual identity documented (colors, fonts, key visual: 5-badge row)
- [x] No generic SaaS language — all copy specific to Alan
- [x] Share copy drafted
- [x] HyperFrames composition created with proper data-attributes
- [x] Text floor (28px) met for all reading elements
- [x] Audio element added
- [ ] Composition lint/check passed
- [ ] Video rendered to `brag.mp4`
- [ ] Poster frame extracted and baked
- [ ] Share copy written