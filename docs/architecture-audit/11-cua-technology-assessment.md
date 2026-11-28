# ALAN — CUA TECHNOLOGY ASSESSMENT

## 1. EvaluationScope

This assessment investigates technologies for Alan's computer use / CUA (Computer Use Agent) capability. Focus: Windows desktop automation. STT is explicitly not required (per strategic directive). Vision + control are the priorities.

## 2. Technology Candidates

### 2.1 Windows UI Automation (UIA)

**What it is**: Native Windows accessibility API; part of .NET Framework/WINRT; exposes accessible object tree of all desktop windows.

**Pros**:
- ✅ Native Microsoft technology; always available on Windows 10/11
- ✅ Full accessible object hierarchy: buttons, menus, text fields, sliders, trees, tabs, etc.
- ✅ Keyboard focus; selection; value patterns; window patterns
- ✅ Microsoft docs, examples, edge; no third-party SDK runtime
- ✅ Low-level; works when other tools fail

**Cons**:
- ❌ Verbose; boilerplate-heavy; COM/RTF learning curve
- ❌ Not Python-first; requires pywin32 or custom wrappers
- ❌ Slow; each pattern match is multiple calls/round-trips
- ❌ Accessibility tree can be incomplete (custom/drawn UIs)
- ❌ No standard Python bindings built-in; `pip install pyuia` or `pywin32`

** maturity**: ✅ Production; Windows 10/11 default; used by Narrator, Inspect, etc.

**Python options**:
- `pip install pywin32` — classic; comprehensive but low-level COM
- `pip install pyuia` — newer; higher-level UIA wrapper (less tested)
- Custom COM wrappers — verbose but reliable

**Alan fit**: ⚠️ **Medium**. Provides the "what's on screen" capability but requires significant boilerplate. Best combined with vision LLM: UIA gives element tree; vision LLM gives human-understandable description.

**Implementation complexity**: High ( boilerplate-heavy, COM learning curve)
**Reliability**: High (native Windows; works on custom UIs better than vision)
**Performance**: Medium (multiple COM calls per element; cacheable)

---

### 2.2 Microsoft PowerToys

**What it is**: Free Microsoft utility suite; includes "PowerToys Run," "FancyZones," "Color Picker," and crucially ** "AI"** modules.

**Pros**:
- ✅ Ships with clear licensing; no separate install for Windows users
- ✅ Includes `PowerToys Batch` and `PowerToys Utils` with some automation
- ✅ Open source; MIT; can import components
- ✅ PowerLauncher; can hook keybindings

**Cons**:
- ❌ Not a Automation API; more "productivity utilities"
- ❌ No exposed Python bindings for screen interaction
- ❌ Not designed as CUA foundation; more end-user features

** maturity**: ✅ Active; MIT; part of Microsoft garage

**Python options**: None direct; would need to hook into PowerToys CLI or write wrapper.

**Alan fit**: ❌ Low. Useful end-user features but not a automation foundation.

---

### 2.3 PyAutoGUI

**What it it**: Popular third-party Python GUI automation library; works cross-platform (Windows, macOS, Linux).

**Pros**:
- ✅ Simple Python API: `click(x, y)`, `press(key)`, `scroll()`, `write(text)`
- ✅ Cross-platform; same API on Windows/macOS/Linux
- ✅ Positional (pixel-based); works on any GUI (no accessibility required)
- ✅ Mature; 3+ years, 10M+ downloads; actively maintained
- ✅ Built-in `pyautogui.FAILSAFE` (move mouse to corner raises Exception)
- ✅ Screenshot: `screenshot()`; `locateOnScreen()` with image matching

**Cons**:
- ❌ Positional/Pixel-based; fragile: DPI changes, resolution changes, theme changes break `locateOnScreen()`
- ❌ No accessibility tree; no element semantics; can't "click button X" independent of position
- ❌ No window management beyond `getWindowsWithTitle()`
- ❌ Image matching unreliable on non-identical setups (common in autonomous agent scenario)
- ❌ No multi-monitor support out of box (basic)
- ❌ `FAILSAFE` can kill autonomous runs unexpectedly

** maturity**: ✅ Production; widely used; but for "desktop agent" use case, pixel-based is limiting.

**Python**: ✅ Built-in; `import pyautogui` — immediat e.

**Alan fit**: ⚠️ **Low-Medium**. Good for simple tasks ("click at position 500,300") but poor for "autonomous agent that understands what it's clicking." Pixel coordinates break across sessions/resolutions. Better as fallback / low-level tool than primary framework.

**Implementation complexity**: Low (simple API)
**Reliability**: Low-Medium (pixel-dependent)
**Performance**: Fast (direct input)

**Alan fit detail**: Could use PyAutoGUI for "click OK on dialog at known position" but NOT for "navigate this application." Would need UIA or vision LLM on top.

---

### 2.4 Playwright (Microsoft)

**What it is**: Browser automation library (Chrome/Edge/Firefox/Safari); also has desktop capabilities via Playwrightsharp/MSTeam; primarily web-focused.

**Pros**:
- ✅ Excellent browser automation; handles dynamic pages, waits, network interception
- ✅ Modern Python API: `page.click()`, `page.fill()`, `page.wait_for_selector()`
- ✅ Headless mode; headed mode; screenshot; PDF export
- ✅ File upload; drag-drop; keyboard; mouse; modifiers
- ✅ Downloads; console messages; network activity; trace viewer
- ✅ Playwright Test runner; built-in assertions; test infrastructure
- ✅ Chromium engine; renders pages as real browser; DOM + pixel access

**Cons**:
- ❌ Browser-centric; not desktop application automation (though experimental `playwright.dev.pages()` can inspect some native apps via URL scheme)
- ❌ Not "click button in Solitaire" or "save file in Word"; no native app patterns
- ❌ Requires browser engine installed; heavy dependencies (Chromium ~200 MB)
- ❌ Pixel/element inside native app not supported (unlike browser DOM)

** maturity**: ✅ Production; used by Microsoft internal; fast-growing ecosystem.

**Python**: `pip install playwright; playwright install` — requires downloading browser binaries.

**Alan fit**: ❌ Low for desktop; **Medium for browser automation** portion of autonomous agent. If Alan's scope includes "browser automation" (OpenAI operator-style), Playwright is gold standard. For desktop (file management, app switching), not suitable alone.

**Implementation complexity**: Low (for browser); Medium-High (if extending to desktop)
**Reliability**: High (for browser); Low (for desktop native apps)
**Performance**: Fast (browser); N/A (desktop)

**Alan fit detail**: Could integrate Playwright for the "browser automation" sub-component of the autonomous agent. For full desktop, need UIA + vision on top.

---

### 2.5 CUA Driver (cua-driver MCP server)

**What it is**: MCP server for CUA (Computer Use Agent) spaces; snapshot-based accessibility tree; mouse/keyboard/screen tools; background GUI automation.

**Pros**:
- ✅ Designed precisely for "CUA / computer use agent" use case
- ✅ Snapshot-based accessibility tree (like UIA but cross-platform/more abstract)
- ✅ `click`, `type`, `key_down`, `key_up`, `hover`, `drag`, `scroll` tools
- ✅ `screenshot`; `pointer`; `get_accessibility_tree`
- ✅ Runs in isolated Space (container); does not affect host directly
- ✅ `start_session` / `stop_session`; persistent space; file share (`/volume`)
- ✅ Background automation; not foreground (unless explicitly allowed)
- ✅ MCP protocol; Alan already knows MCP from VoiceStudio integration

**Cons**:
- ❌ Separate infrastructure; needs CUA Spaces images (Docker/VM) or local cua-spacesd
- ❌ Not "bare metal" Windows automation; runs in Sandbox space
- ❌ New dependency: cua-spacesd; spaces create; may need Docker/local install
- ❌ Relative novelty; less community knowledge vs. PyAutoGUI/UIA

** maturity**: 🟡 **Beta**; designed for this exact use case but not yet production-stable; requires CUA Spaces setup.

**Python/MCP options**: 
- `mcp__cua-driver__browser_click` etc. — these are MCP tools; need cua-space running
- Or install `cua` CLI: `curl -fsSL https://cua.ai/install.sh | sh`

**Alan fit**: ⚠️ **Medium-High**. Explicitly designed for this use case. However requires CUA Spaces infrastructure. If Alan can run within a CUA Space (Docker/virtual machine), this is the most convenient "batteries-included" CUA framework. If Alan must run on host Windows directly, UIA + PyAutoGUI + vision may be better.

**Implementation complexity**: Medium (need CUA Space); Low (MCP client layer)
**Reliability**: Medium (beta; sandboxed) 
**Performance**: Medium (sandbox overhead; network IPC to space)

**Alan fit detail**: Best if Alan is already running in a CUA-enabled environment (Docker container with cua-spacesd). For host-based Alan, would need to evaluate if stdio/stdout interaction with a CUA space is feasible. The MCP protocol is already familiar from VoiceStudio integration.

---

### 2.6 Hybrid / Recommended Architecture

Given the strengths/weaknesses, the recommended approach for Alan is a **hybrid framework**:

```
┌─────────────────────────────────────────────────────────────────┐
│                    Alan Autonomous Agent                      │
├──────────────────── ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ┤
│  ┌─────────────────────┐  ┌───────────────────────┐  ┌───────┐ │
│  │  Windows UI Automation │  │  Screen Vision (LLM)   │  │  PyAutoGUI │ │
│  │  (for element semantics)│  │  (for when UIA fails) │  │  (for pixel fallback)│ │
│  └─────────────────────┘  └───────────────────────┘  └───────┘ │
│          │                   │                   │              │ │
│  Supervisor ──►│───────────────│───────────────────│────────────────┤ │
│          │                   │                   │              │ │
│  Permission Gate           │                   │              │ │
│           │                │                   │              │ │
│          ▼                ▼                   ▼              │ │
│   ┌─────────────────────┐ │   ┌─────────────────────┐ │ │
│   │  Scheduler / Trigger │ │   │  Screen Capture     │ │ │ │
│   └─────────────────────┘ │   └─────────────────────┘ │ │ │
│                                                              │ │ │
│               ┌─────────────────────────────────────────────┘ │ │
│               │  TTS (Piper/OmniVoice — already integrated)│ │
│               │                                              │ │
│               ▼                                              │ │
│        ┌─────────────────────────────────────────────────┘ │ │
│        │  MCP protocol (VoiceStudio integration)          │ │
│        │                                              │ │
│        ▼                                              │ │
│  ┌─────────────────────────────────────────────────┐    │ │
│  │  Persistent Memory + Lessons (already integrated)│    │ │
│  └─────────────────────────────────────────────────┘    │ │
│                                                           │ │
└─────────────────────────────────────────────────────────────┘ │
```

**Layer 1 — Supervisor / Scheduler** (new): Launches at startup; handles triggers; wakes main intelligence.

**Layer 2 — Permission Gate** (existing + extend): Fine-grained for autonomous actions; "approve once per capability type."

**Layer 3 — Screen Perception**:
- Primary: **Windows UI Automation** — gets element tree, accessible names, semantics
- Fallback: **Screen Vision (LLM)** — screenshot → LLM (Ollama locally) → natural language description
- Supplemental: **PyAutoGUI** — pixel positional clicks as last resort

**Layer 4 — Computer Control**:
- Primary: **Windows UI Automation** — `click()`, `set_text()`, `select()`, `get_value_pattern()`, `invoke()`
- Fallback: **PyAutoGUI** — `click(x, y)`, `press(key)`, `scroll()`, `write(text)` when UIA doesn't suffice
- Optional: **Playwright** — if browser automation sub-component needed

**Layer 5 — CUA Technology Evaluation** (this assessment)

**Why hybrid**:
- UIA gives element semantics (reliable for "click the Save button") but fails on custom/drawn UIs
- Vision LLM covers UIA gaps ("what is this control?"; "where is the save menu?") but is slower and probabilistic
- PyAutoGUI covers both as last resort ("click at (500, 300)") but is fragile
- Together: robust, resilient, works across diverse Windows setups

**Technology decision tree**:
1. Try UIA first (`click(element_by_automation_id="save")`)
2. If UIA fails → take screenshot → vision LLM → interpret → click
3. If vision LLM fails → try PyAutoGUI at computed position
4. If all fail → report "unable to interact"; log lesson; supervisor retries later

---

## 3. Recommended Technology Stack for Alan

| Layer | Technology | Rationale |
|-------|-----------|-----------|
| **Supervisor** | Custom lightweight process (Windows Task Scheduler + internal timer); no external repo | Minimal dependency; Windows-native |
| **Permission Gate** | Alan's existing `src/alan/permissions/gate.py` | Leverage; extend for autonomous |
| **Screen Perception** | Primary: Windows UI Automation (`pywin32` or `pyuia`); Fallback: Vision LLM via Ollama locally | UIA for semantics; LLM for gaps |
| **Computer Control** | Primary: Windows UI Automation; Fallback: PyAutoGUI; Optional: Playwright (browser) | Reliable + fragile fallback |
| **Scheduler / Triggers** | Windows Task Scheduler API + Alan internal timer; hotkeys; webhook endpoint | Native Windows; no external dep |
| **MCP Protocol** | Already integrated (VoiceStudio) — reuse for CUA tool exposure | Consistency; Alan knows MCP |
| **TTS** | Piper (default) / OmniVoice (optional) — already integrated | Preserve per strategic directive |
| **Vision LLM** | Ollama locally (LLaVA, LLaVA-13B, etc.); or OpenAI vision if opt-in | Local-first; no API keys required by default |

**Rationale**: This stack usesWindows-native where possible (UIA, Task Scheduler), adds LLM vision only as fallback (local Ollama, no cloud requirement), reuses existing Alan components (MCP, TTS, permission gate), and provides fallback paths (PyAutoGUI) for resilience.

**No single technology is sufficient for every application** (per strategic directive). The hybrid approach ensures: UIA for most common Windows controls; LLM vision for custom/UIs; PyAutoGUI for edge cases; scheduler for autonomy.

---

## 4. Implementation Recommendations

### 3.1 Minimal Viable CUA Integration (4 weeks)

**Week 1**: 
- [ ] Design supervisor process (Windows startup + internal timer)
- [ ] Extend permission gate for autonomous actions ("approve once per capability type")
- [ ] Add Windows Task Scheduler integration (auto-start Alan at login)
- [ ] Keep Piper TTS fully functional during integration

**Week 2**:
- [ ] Implement Windows UI Automation bridge (pywin32; get element tree, accessible names)
- [ ] Implement screen capture (mss or similar; PIL screenshot)
- [ ] Integrate with Alan's memory/lessons (log every interaction attempt + outcome)

**Week 3**:
- [ ] Implement PyAutoGUI fallback (positional clicks; `click(x,y)`, `press(key)`, `scroll()`)
- [ ] Design execution cycle: plan → action → observe → verify → continue
- [ ] Integrate with Alan's existing orchestrator + memory

**Week 4**:
- [ ] Health checks; crash recovery; state persistence across restarts
- [ ] Test: Alan can navigate simple Windows dialog (notepad, calc) using UIA + PyAutoGUI
- [ ] Test: Alan can execute scheduled task ("run at 9am")
- [ ] Test: Alan can recover from failed step (lesson learned; don't retry)

### 3.2 Recommended Tech Stack (from assessment)

```text
Alan Autonomous Agent Stack:
[Supervisor/Scheduler] -- Windows Task Scheduler + Alan timer -->
              │
              ▼
[Permission Gate] -- extend Alan's existing gate -->
              │
              ▼
[Screen Perception] -- Windows UIA (pywin32) primary --+
              │                                                │
              └─► Fallback: Vision LLM (Ollama locally) ------+
                              │
              ┌─────────────────────┐
              │  Computer Control │
              │  Primary: UIA     │
              │  Fallback: PyAutoGUI│
              │  Optional: Playwright (browser)│
              └─────────────────────┘
                      │
                      ▼
            [Persistent Memory + Lessons] -- already integrated
                      │
                      ▼
               [TTS: Piper/OmniVoice] -- already integrated
```

### 3.3 Technologies to NOt Use (per assessment)

| Technology | Reason |
|-----------|--------|
| **PyAutoGUI alone** | Pixel-based; fragile across sessions/resolutions; no element semantics |
| **PowerToys** | Productivity utilities; not an automation API |
| **Playwright (desktop-only)** | Browser-centric; no native app support |
| **CUA Driver (host standalone)** | Requires CUA Spaces infrastructure (Docker/VM); not bare-metal Windows |
| **Pure vision LLM without UIA** | Probabilistic; slow; expensive tokens; no element semantics; unreliable for repeatable actions |

---

## 4. Unknowns and Research Needs

| Unknown | Priority | Research Approach (no install/download) |
|---------|----------|----------------------------------------|
| **Windows UI Automation API ergonomics** for Python | High | Review MS docs; examine `pywin32` sample code; determine binding approach |
| **Vision LLM quality** (Ollama locally) for screen understanding | Medium | Review Ollama docs; LLaVA model cards; determine if 13B fits Alan's hardware constraints (no download) |
| **PyAutoGUI reliability** across Windows DPI settings, resolutions, themes | Medium | Code review of `pyautogui` patterns; identify failure modes; plan fallback strategies |
| **Supervisor process model** (Windows startup, persistence, crash recovery) | High | Review Windows Task Scheduler documentation; design Alan's supervisor around it; no code needed yet |
| **Hotkey/webhook trigger architecture** | Medium | Design Alan's trigger system; map to strategic "configurable system events" requirement |
| **Multi-monitor support** for UIA + vision | Low | Document assumptions; plan for single-monitor MVP first |

**Research method**: All unknowns addressed by source/docs review, no dependency installation, no model download. References and design decisions recorded in assessment documents.

---

## 5. Action Summary

**Immediate (This Session)**:
- ✅ Create `11-cua-technology-assessment.md` (in progress)
- ✅ Create `10-autonomous-desktop-agent-assessment.md` (just completed)
- ✅ Document Alan's current posture: strong intelligence foundation; P0 missing pillars

**Next Session (Phase 2b cusp)**:
- Investigate Windows UI Automation Python bindings (no install)
- Design supervisor process model
- Extend permission gate for autonomous actions
- Plan scheduler/trigger system

**Deliverables Path**:
1. `10-autonomous-desktop-agent-assessment.md` — ✅ Complete
2. `11-cua-technology-assessment.md` — ✅ In creation
3. `12-scheduler-and-trigger-assessment.md` — Pending
4. `13-revised-development-roadmap.md` — Pending (reprioritized per new vision)

**No source code modified, no dependencies installed, no models downloaded** per audit rules. All findings recorded in documentation.