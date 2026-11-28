# /brag — Alan Self-Brag Plan

**Project:** Alan — A personal assistant that lives on your machine  
**Tone:** `default` (playful, clean, postable) — "eating your own dog food, with sophistication"  
**Format:** landscape (1920×1080)  
**Duration:** ~18 seconds  
**Output:** `brag-output-2026-11-11-171105/`

---

## 1. What is the app?
Alan is an offline-first personal assistant that lives on your machine. It remembers what you tell it, works while you're away, asks before it touches anything, and never claims it did something it didn't. It's a terminal app with a friendly `you>` prompt that plans, calls tools, checks its own work, and reports back.

## 2. Funniest/most impressive claim?
"The terminal app that remembers everything and asks before it acts." — The permission gate system is uniquely honest for a coding agent, and the humor comes from how rigorously Alan asks "are you sure?" before every write operation.

## 3. Visual hook?
The QR-like terminal prompt `you>` + the badge stack (Python + Platform + Offline-first + Memory + License) lined up above it. The smugness of all those "first badges" in offline mode. The `config/settings.toml` gear icon implied by the "asks before it acts" philosophy.

## 4. What from actual UI?
- The badge row at the top of README (the five Shields.io badges)
- The `you>` terminal prompt
- The permission gate modal (ask/before it acts)
- The `/memory` and `/recall` commands
- The `alan doctor` status screen
- The voice/whisper sidecar pipeline

## 5. Shortest satisfying video?
15 seconds minimum. The hook (QR-like prompt) + one highlight (permission gate) + the badge row = ~12s. 18s sweet spot to include the doctor screen and a brief recall demo.

## 6. Tone fit?
Brand personality from Alan's site: "It asks before it acts." → Earnest about quality, deliberately careful in delivery. The joke is that the work backs it up.  
Preset: `default` (playful, clean, postable)  
Creative direction: "careful personal assistant launch — the Anti-Vibecoder"

## 7. Audio?
Warm corporate bed with one distinct SFX: the "question mark" ding when a permission gate opens. Music should feel like it's thinking — minimal, contemplative, with a soft keyboard pad. No speech/narration.

## 8. Share caption?
`Alan: The personal assistant that asks before it acts.`

## 9. User flow worth showing?
Entry → key action → result:
- User types `/memory ingest "I had pizza for lunch"` → Alan stores it with confirmation → User types `/recall pizza` → Alan retrieves it + "Gotcha, it was pepperoni too"

Not the landing page's section list — the working app.

---
---

## Visual Identity Summary
- **Badges:** Shield.io style (Python, Platform, Offline-first, Memory, License)
- **Primary color:** Python 3.12 teal (`#3776AB`)
- **Background:** Not applicable — terminal-facing, but video would use paper-white or the badge teal
- **Display font:** System UI / monospace for the `you>` prompt
- **Key visual:** The badge row + permission modal interaction
- **Mood:** Offline-first, careful, verified-on-disk, not claiming what it isn't

---

## Creative Laws (Always)
- **Short.** 15–25s. Not one second more without a reason.
- **Readable.** Pace from motion and cuts, never flashing text.
- **Specific.** Must feel made for Alan, not generic SaaS.
- **Show the thing.** At least one scene must display actual UI — the permission gate, badge row, or `you>` prompt.
- **No generic SaaS language.** "Streamline your workflow" banned. Use Alan's actual copy.
- **The hook is everything.** First 2 seconds decide if someone stays.
- **Funny earns its place.** Humor from Alan's absurd honesty, not forced.
- **Pattern:** `Hook (2-3s) → Reveal (2-4s) → 2-3 sharp highlights (5-12s) → Punchline/outro (2-4s)`