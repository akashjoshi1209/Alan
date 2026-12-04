"""Alan - configuration and paths.

Everything is resolved relative to the project root, so one folder holds the
whole assistant. Set ALAN_HOME to override the detected root.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore

from dotenv import load_dotenv


def _find_home() -> Path:
    env = os.environ.get("ALAN_HOME")
    if env:
        p = Path(env).expanduser()
        if p.is_dir():
            return p.resolve()
    # This file lives at <home>/src/alan/config.py
    return Path(__file__).resolve().parents[2]


HOME: Path = _find_home()

#: The one Android device Phase 1 is allowed to touch. The gate script pins the
#: same serial on every ADB call; Python repeats that pin structurally so an LLM
#: argument can never redirect phone tools to another device.
PHONE_PINNED_SERIAL = "QCAENF75C65P8SPB"

CONFIG_DIR: Path = HOME / "config"
DATA_DIR: Path = HOME / "data"
LOG_DIR: Path = DATA_DIR / "logs"
SESSION_DIR: Path = DATA_DIR / "sessions"
COGNEE_DIR: Path = DATA_DIR / "cognee"
MODELS_DIR: Path = HOME / "models"
ENV_FILE: Path = CONFIG_DIR / ".env"
SETTINGS_FILE: Path = CONFIG_DIR / "settings.toml"

for _d in (CONFIG_DIR, DATA_DIR, LOG_DIR, SESSION_DIR, COGNEE_DIR, MODELS_DIR):
    try:
        _d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

# Load API keys from config/.env into the environment.
load_dotenv(ENV_FILE, override=False)


@dataclass
class ProviderSettings:
    name: str
    model: str = ""
    base_url: str = ""
    #: Lower wins when several backends are eligible for a request (0 = most
    #: preferred). 100 means "no opinion", which is what every provider reports
    #: when this file does not say otherwise -- so an unset priority never
    #: masquerades as a strong one. Alan ships cloud = 0, ollama = 10, which is
    #: what makes a configured key actually get used; set them equal to return
    #: to local-first.
    priority: int = 100
    #: What the model is good at: fast, reasoning, coding, vision, embedding,
    #: general. Empty means UNKNOWN, not a name-based guess. Declare categories
    #: explicitly when they are verified; ``vision`` is never inferred from a
    #: model name. Unknown names are ignored, not fatal.
    categories: tuple[str, ...] = ()
    #: Explicit, verified model capabilities: ``{model_id: (capability, ...)}``.
    #: A model id must match exactly. This is the only config-driven way to
    #: claim a model capability such as VISION; names are never inspected.
    model_capabilities: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: KV-cache window for local models. Every doubling of this costs memory
    #: whether or not a prompt ever gets that long, and on a 4 GB machine that
    #: memory is the difference between a model that stays resident and one that
    #: is evicted and paged back in mid-answer. 0 leaves Ollama's default.
    num_ctx: int = 0
    #: How long Ollama holds the model in RAM after a request, e.g. "30m".
    #: A chat turn pauses while the user reads and types; reloading the model
    #: costs ~12 s, which is charged entirely to the next answer.
    keep_alive: str = ""
    #: Per-provider output ceiling. 0 means "use the global [alan] max_tokens".
    #: The dedicated vision provider overrides it so a forced-choice reply
    #: cannot spend 1024 tokens on hidden reasoning before answering.
    max_tokens: int = 0
    #: Ceiling on the TCP + TLS handshake to a cloud endpoint, in seconds.
    #:
    #: Kept separate from the read timeout because the two fail for unrelated
    #: reasons and want unrelated answers: a slow handshake means the network
    #: path is slow or filtered, a slow read means the model is still thinking.
    #:
    #: The SDKs ship connect = 5.0s, which is too tight for any link that runs
    #: through a TLS-inspecting proxy or an antivirus web filter. Measured on
    #: this machine at ~10.5s per connection with Quick Heal's web-security
    #: driver active, which surfaced as ``groq stream failed: Request timed
    #: out.`` -- the API answered correctly the moment the handshake was
    #: allowed to complete, so the timeout was reporting the local filter as if
    #: it were the provider. Read and write keep the SDK default, so a hung
    #: generation is still bounded and this only widens the connect phase.
    connect_timeout: float = 30.0


#: The env var holding each provider's key.
#:
#: One map, used by :func:`get_api_key` and by the provider constructors, so a
#: provider cannot be added without its key being reachable -- and, guarded by a
#: test, without its name appearing in ``interfaces.types._SECRET_ENV_NAMES`` so
#: the key is masked before it can reach a log line or a remote model.
API_KEY_ENV: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "groq": "GROQ_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}

#: The vocabulary accepted in ``categories`` and ``model_capabilities``.
#: Kept as plain strings so config.py never imports the model stack (and cannot
#: create an import cycle with it). Unknown names are dropped, never guessed.
_ALLOWED_CATEGORIES = frozenset(
    {"fast", "reasoning", "coding", "vision", "embedding", "general"}
)
_ALLOWED_CAPABILITIES = frozenset(
    {
        "tool_calling",
        "vision",
        "audio",
        "reasoning",
        "streaming",
        "structured_output",
    }
)


def _split_explicit_names(values: object) -> tuple[str, ...]:
    """Split an explicit declaration into individual names.

    Strings may be comma/pipe/semicolon separated (operator chat input), while
    sequences come from settings files. Empty and unknown names are left for the
    caller to filter; names are never guessed from surrounding text.
    """
    if isinstance(values, str):
        parts = values.replace("|", ",").replace(";", ",").split(",")
        return tuple(part.strip() for part in parts if part.strip())
    try:
        return tuple(
            str(value).strip()
            for value in (values or ())  # type: ignore[arg-type]
            if str(value).strip()
        )
    except TypeError:
        return ()


def normalize_categories(values: object) -> tuple[str, ...]:
    """Normalize an explicit category declaration, dropping unknown names."""
    result: list[str] = []
    for value in _split_explicit_names(values):
        name = value.lower()
        if name in _ALLOWED_CATEGORIES and name not in result:
            result.append(name)
    return tuple(result)


def normalize_model_capabilities(values: object) -> dict[str, tuple[str, ...]]:
    """Normalize ``{model_id: (capability, ...)}`` declarations.

    Only exact model ids are preserved. No name-based capability inference is
    performed: a missing entry is UNKNOWN, never SUPPORTED.
    """
    if not isinstance(values, dict):
        return {}
    result: dict[str, tuple[str, ...]] = {}
    for model_id, declared in values.items():
        if not isinstance(model_id, str) or not model_id:
            continue
        caps: list[str] = []
        for value in _split_explicit_names(declared):
            name = value.lower()
            if name in _ALLOWED_CAPABILITIES and name not in caps:
                caps.append(name)
        if caps:
            result[model_id] = tuple(caps)
    return result


#: Every provider Alan can construct, in registration order. Ties in the router
#: fall back to this order, so it doubles as the precedence list; local comes
#: last on purpose, so a cloud model that scores the same wins.
#:
#: This tuple is the *only* list of provider names. ``llm._NAMES`` and
#: ``runtime.build_router`` both import it -- they each used to carry their own
#: copy, which meant a new provider could be constructed by one path and
#: silently unknown to the other.
PROVIDER_NAMES: tuple[str, ...] = (
    "openai",
    "anthropic",
    "groq",
    "openrouter",
    "ollama",
    "ollama-vision",
    "ollama-door-vision",
)


def _provider_attr(name: str) -> str:
    """Field name on :class:`Settings` for a provider id.

    Python identifiers cannot contain a hyphen, so ``ollama-vision`` is stored
    as ``ollama_vision`` while config files, routing preferences and registries
    keep the canonical hyphenated id.
    """
    return name.replace("-", "_")


#: Built-in defaults per provider, and with them the shipped routing policy.
#:
#: ``priority`` here is what "a configured key is actually used" means in one
#: number: any cloud provider ranks (0) above the local model (10), so adding a
#: key to ``config/.env`` changes which model answers. Set them equal in
#: settings.toml to go back to local-first. Categories are stated rather than
#: probed -- they come from each vendor's own capability list, because the only
#: automatic alternative is guessing from the model name, and "gpt-4o-mini" and
#: "qwen2.5:1.5b" guess identically.
#:
#: Endpoints below were verified against the live services during
#: implementation (GET /models: groq 200 with qwen/qwen3.8-27b present,
#: openrouter 200 with 464 models), not taken from memory.
_PROVIDER_DEFAULTS: dict[str, dict] = {
    "openai": {
        "model": "gpt-4o-mini",
        "priority": 0,
        "categories": ("general", "fast", "coding"),
    },
    "anthropic": {
        "model": "claude-3-5-sonnet-latest",
        "priority": 0,
        "categories": ("general", "fast", "coding"),
    },
    "groq": {
        "model": "qwen/qwen3.8-27b",
        "base_url": "https://api.groq.com/openai/v1",
        "priority": 0,
        "categories": ("general", "fast", "coding"),
    },
    "openrouter": {
        # ":free" pins this to OpenRouter's no-charge pool; an id without it
        # bills per token. The previous id
        # ("nvidia/nemotron-3-super-120b-a12b:free") was retired and now
        # returns 404 with a pointer to the paid slug, so this points at a
        # sibling that is still in the free pool. A reasoning model, so "fast"
        # is dropped in favour of the honest "reasoning" claim. Keep this in
        # step with [openrouter] in config/settings.toml.
        "model": "nvidia/nemotron-3-ultra-550b-a55b:free",
        "base_url": "https://openrouter.ai/api/v1",
        "priority": 0,
        "categories": ("general", "reasoning", "coding"),
    },
    "ollama": {
        "model": "qwen3.5:4b",
        "base_url": "http://127.0.0.1:11434",
        "priority": 0,
        "categories": ("general", "fast"),
        "num_ctx": 2048,
        # This machine has 4 GB RAM and Ollama can hold only one of the 4B and
        # door 2B models. Unload immediately so an ordinary chat turn cannot
        # displace the always-on door model for 30 minutes.
        "keep_alive": "0",
    },
    # Dedicated on-demand camera vision. Kept separate from chat so a VLM is
    # never loaded for ordinary text turns, and a text model is never tricked
    # into claiming image input. The capability is explicit: model names are
    # never inspected for "vision".
    "ollama-vision": {
        # Benchmarked on this machine with the same forced-choice door prompt:
        # qwen3-vl:4b is a thinking variant that ignored think=false and spent
        # 22-84 s generating hidden reasoning before returning an empty answer.
        # qwen3.5:4b answered correctly with no hidden reasoning in ~0.24 s.
        "model": "qwen3.5:4b",
        "base_url": "http://127.0.0.1:11434",
        "priority": 0,
        "categories": ("vision",),
        "model_capabilities": {"qwen3.5:4b": ("vision",)},
        "num_ctx": 2048,
        # On-demand vision is rare; keep_alive=0 releases the 4B weights as soon
        # as the request finishes so the always-on 2B door model is not evicted
        # for hours. Door Watch re-warms its own model when it sees it missing.
        "keep_alive": "0",
        "max_tokens": 32,
    },
    # Dedicated low-latency VLM for Door Watch only. On this machine the 4B
    # endpoint took ~6.2 s per forced-choice answer while qwen3.5:2b-q4_K_M
    # answered the same three-frame composite in ~1.3-1.9 s warm. Ordinary
    # camera vision still uses [ollama-vision]; only Door Watch prefers this one.
    "ollama-door-vision": {
        "model": "qwen3.5:2b-q4_K_M",
        "base_url": "http://127.0.0.1:11434",
        "priority": 0,
        "categories": ("vision",),
        "model_capabilities": {"qwen3.5:2b-q4_K_M": ("vision",)},
        "num_ctx": 2048,
        "keep_alive": "24h",
        "max_tokens": 32,
    },
}


def _provider_defaults(name: str) -> ProviderSettings:
    """Defaults for one provider. One dict, so TOML parsing and ``Settings()``
    built in code can never disagree about what a provider's priority is."""
    preset = _PROVIDER_DEFAULTS.get(name, {})
    return ProviderSettings(
        name=name,
        model=str(preset.get("model", "")),
        base_url=str(preset.get("base_url", "")),
        priority=int(preset.get("priority", 100)),
        categories=normalize_categories(preset.get("categories", ())),
        model_capabilities=normalize_model_capabilities(
            preset.get("model_capabilities", {})
        ),
        num_ctx=int(preset.get("num_ctx", 0) or 0),
        keep_alive=str(preset.get("keep_alive", "") or ""),
        max_tokens=int(preset.get("max_tokens", 0) or 0),
        connect_timeout=float(preset.get("connect_timeout", 30.0)),
    )


@dataclass
class MemorySettings:
    enabled: bool = True
    #: auto | cognee | mem0 | json | none
    backend: str = "auto"
    base_url: str = "http://127.0.0.1:8012"

    dataset: str = "alan"
    top_k: int = 5
    max_context_tokens: int = 512
    auto_recall: bool = True
    auto_remember: bool = True
    #: Used when the primary backend is unreachable, so Alan never loses memory.
    fallback: str = "json"
    #: mem0 extraction model. Empty -> the configured Ollama model.
    mem0_model: str = ""
    mem0_embedder: str = "BAAI/bge-small-en-v1.5"
    mem0_base_url: str = "http://127.0.0.1:11435"
    mem0_store_path: str = ""

    #: --- the local SQLite store (the default backend) -----------------
    #: Empty -> ``DATA_DIR/memory/memory.db``. One file, no sidecar.
    local_db: str = ""
    #: Add the query-vector reordering signal when the embedding model is up.
    #: Turning this off costs nothing but the paraphrase recall; the store
    #: still writes, still searches and still persists.
    local_embed: bool = True
    #: Embedding model on the local Ollama. Defaults to the same model the
    #: knowledge store uses, so Ollama never has to hold two embedding models
    #: on a machine that only has a few hundred MB to spare.
    local_embed_model: str = "nomic-embed-text"
    #: How long one turn may wait for a query embedding before falling back to
    #: the lexical answer it already has. Bounded on purpose: this runs in
    #: front of the first token, and a cold model can take tens of seconds.
    local_vector_budget_ms: int = 150


@dataclass
class PermissionSettings:
    """The operator's side of the permission model (brief section 12).

    ``ceiling`` is the highest risk any agent may reach. Agents cannot raise it;
    only this file can.
    """

    ceiling: str = "medium_risk"
    auto_confirm: bool = False
    #: Keep user facts and memory operations on this machine. True by default,
    #: because what Alan recalls is about the user. Setting it to false lets a
    #: cloud model handle a private request -- an operator decision, made
    #: deliberately here rather than inferred from a prompt.
    local_only: bool = True
    #: Capabilities to refuse outright, in addition to the hardcoded FORBIDDEN set.
    deny: tuple[str, ...] = ()
    #: Raw ``[[permissions.rules]]`` entries from settings.toml, validated at
    #: load time (an unknown effect fails loudly) and turned into a RuleSet by
    #: the runtime when it builds the gate. Rules can only come from this file;
    #: nothing in Alan writes them.
    rules: tuple[dict, ...] = ()


@dataclass
class SchedulerSettings:
    """Always-on background tasks (Phase 1).

    ``enabled=false`` builds no scheduler at all -- no thread, no store, and
    ``/activity`` says so. The defaults are deliberately conservative: one task
    at a time (structural, not configurable) and a ten-minute ceiling per run.
    """

    enabled: bool = True
    #: How often the loop looks for due work, in seconds.
    tick_seconds: float = 5.0
    #: Wall-clock ceiling for one task run. Exceeding it records a failed run
    #: and lets the loop continue; the abandoned worker finishes in background.
    task_timeout: float = 600.0


@dataclass
class MusicSettings:
    """Local music settings with optional YouTube OAuth client credentials."""

    enabled: bool = True
    preferred_service: str = "youtube_music"
    profile_path: str = ""
    daily_discovery: bool = True
    discovery_time: str = "09:00"
    youtube_client_id: str = field(
        default_factory=lambda: os.environ.get("ALAN_YOUTUBE_CLIENT_ID", "").strip()
    )
    youtube_client_secret: str = field(
        default_factory=lambda: os.environ.get("ALAN_YOUTUBE_CLIENT_SECRET", "").strip()
    )
    youtube_token_path: str = ""


@dataclass
class TelegramSettings:
    """Phone bridge to the approval queue (Phase 4).

    Disabled in effect by default: a blank ``bot_token`` builds no bridge at
    all, starts no thread and never touches the network. When configured, only
    ``chat_id`` may decide -- anyone else is ignored entirely. The bridge
    long-polls the Telegram Bot API (Alan dials out), so there is no webhook,
    no open port and nothing for the local network to expose.
    """

    enabled: bool = True
    #: From @BotFather. LEAVE EMPTY to disable the whole bridge.
    bot_token: str = ""
    #: The one chat that may decide. A token that leaks to a wrong chat still
    #: leaks nothing but silence.
    chat_id: str = ""
    #: Seconds each ``getUpdates`` call waits for a message (Telegram caps 50).
    long_poll: float = 20.0
    #: Pause between polls after a network error.
    retry_seconds: float = 3.0
    #: Announce task.started/finished/failed to the operator's chat too, so the
    #: phone is a place results reach you, not just decisions. A task waiting
    #: for approval is already announced by the approval line, so it is not
    #: repeated here.
    notify_tasks: bool = True


@dataclass
class ToolSettings:
    """Which capability providers are wired up."""

    #: browser is off by default (ADR-003) and execution off until enabled.
    execution: bool = False
    #: File API root and default subprocess working directory. This is not an
    #: OS sandbox; arbitrary commands can still access the whole machine.
    execution_root: str = ""
    browser: bool = False
    coding: bool = False
    #: The internet backends (Exa search + Jina Reader) are zero-config, so
    #: they default on: `web.search` / `web.open` stop needing the browser
    #: sidecar to fetch a page. The permission gate is unchanged -- these
    #: backends run *through* the same web.* tool specs.
    internet: bool = True
    #: Namespaces to register from the standard tool set.
    include: tuple[str, ...] = ("filesystem", "shell", "web", "memory", "system")


@dataclass
class CUASettings:
    """Computer-use automation: window inspection, input, media, cursor.

    CUA lets Alan act on the desktop -- click buttons, type into fields,
    list windows, read the accessibility tree, control media -- whenever a
    task needs it. Every action goes through the permission gate and needs
    the operator's explicit ``cua.act`` grant.
    """

    enabled: bool = True
    observe: bool = True
    act: bool = False


@dataclass
class PhoneSettings:
    """Hidden-display phone tools for the one pre-authorized Android device.

    Phone support is off by default: opening the bridge is a deliberate operator
    action, and Alan must start normally when no phone is present. The serial is
    pinned here as well as in the transport, so a config typo cannot point these
    tools at a different handset.
    """

    enabled: bool = False
    serial: str = PHONE_PINNED_SERIAL
    adb_path: str = r"C:\Users\joshi\tools\android-sdk\platform-tools\adb.exe"
    scrcpy_path: str = r"C:\Users\joshi\tools\scrcpy\scrcpy.exe"
    command_timeout: float = 15.0
    screenshot_timeout: float = 20.0
    collector_timeout: float = 15.0
    virtual_display_required: bool = True
    logging_enabled: bool = True
    #: Autonomous phone tasks are off until an operator explicitly enables them.
    autonomy_enabled: bool = False
    #: The Phase 3D-D collector bridge is off by default. Enabling it permits
    #: the already-approved executor to invoke the pinned transport when its
    #: validated collector queue is empty; it never widens allowed actions.
    collector_bridge_enabled: bool = False
    global_pause: bool = False
    max_actions_per_task: int = 40
    max_actions_per_minute: int = 30
    max_task_duration_seconds: float = 600.0
    max_consecutive_failures: int = 3
    max_repeated_actions: int = 3
    max_recovery_attempts: int = 3
    require_action_verification: bool = True
    #: Maximum span of one observation cycle. The three observation tools must
    #: agree on display, correlation id and time inside this window; anything
    #: older or wider is treated as stale and fails closed.
    observation_max_window_seconds: float = 60.0

    def __post_init__(self) -> None:
        # Not a warning and not a prompt: there is no supported path that aims
        # phone tools at another serial.
        self.serial = PHONE_PINNED_SERIAL
        # Programmatic construction must be as bounded as the config overlay.
        self.collector_timeout = max(1.0, min(float(self.collector_timeout), 30.0))
        self.collector_bridge_enabled = bool(self.collector_bridge_enabled)
        self.max_actions_per_task = max(1, min(int(self.max_actions_per_task), 200))
        self.max_actions_per_minute = max(1, min(int(self.max_actions_per_minute), 120))
        self.max_task_duration_seconds = max(
            1.0, min(float(self.max_task_duration_seconds), 3600.0)
        )
        self.max_consecutive_failures = max(1, min(int(self.max_consecutive_failures), 20))
        self.max_repeated_actions = max(1, min(int(self.max_repeated_actions), 20))
        self.max_recovery_attempts = max(0, min(int(self.max_recovery_attempts), 10))
        self.observation_max_window_seconds = max(
            5.0, min(float(self.observation_max_window_seconds), 300.0)
        )


@dataclass
class VisionSettings:
    """Vision: CUA grounding + camera-based visual perception.

    CUA grounding (click, type_text): when enabled, cua.click and cua.type_text
    first take a screenshot, then use a vision model to locate the target
    element by natural language description before acting. Requires
    VISION_API_KEY, VISION_BASE_URL and VISION_MODEL.

    Camera-based visual perception: Alan can capture a frame from the Iriun
    Webcam (or auto-detected camera) and send it to a vision-capable model for
    analysis. Supports on-demand vision ("Alan, what am I holding?") and
    continuous awareness (periodic sampling).
    """

    enabled: bool = False
    #: Vision API key for CUA grounding. Empty means vision is unavailable and
    #: CUA falls back to raw coordinates.
    api_key: str = ""
    #: Base URL of the vision-capable model API (OpenAI-compatible).
    base_url: str = ""
    #: Model id for vision/grounding (e.g. a VLM that returns bounding boxes).
    model: str = ""
    #: Timeout in seconds for a single vision request.
    timeout: float = 30.0

    # --- camera-based visual perception ---
    #: Preferred provider for camera analysis (empty = router decides). This is
    #: a provider id, not a model name; ``ollama-vision`` keeps the VLM path
    # separate from ordinary chat.
    prefer_provider: str = ""
    #: Legacy preferred model for camera analysis (empty = router decides).
    prefer_model: str = ""
    #: Continuous awareness sampling interval in seconds (0 = disabled).
    sample_interval_seconds: float = 0.0
    #: Minimum seconds between continuous-awareness samples.
    min_sample_gap_seconds: float = 5.0
    #: Keep captured frames on disk (False = memory only).
    keep_frames: bool = False


@dataclass
class CameraSettings:
    """Camera source for Alan's visual perception.

    By default Alan reads OPPO through a USB ADB tunnel and falls back to its
    Wi-Fi endpoint. Samsung remains on Wi-Fi. A pipe inside a comma-separated
    URL entry marks ordered fallbacks. Clear ``urls`` to fall back to a local
    camera, such as Iriun Webcam.
    """

    enabled: bool = True
    #: Camera index to open when ``urls`` is empty. Empty = auto-detect Iriun.
    camera_index: str = ""
    #: Comma-separated PhoneCam URL groups. Pipe-separated entries are fallbacks.
    urls: str = (
        "http://127.0.0.1:18080/snapshot|"
        "http://192.168.1.32:8080/snapshot, "
        "http://192.168.1.30:8080/snapshot"
    )
    #: Requested capture resolution and FPS.
    width: int = 1280
    height: int = 720
    fps: float = 15.0


@dataclass
class DoorWatchSettings:
    """Samsung-only door entry/exit greeting watcher.

    The watcher reads one PhoneCam snapshot endpoint, watches a rectangular
    door region, and tracks temporary motion candidates across a virtual line.
    Only then does the dedicated local VLM verify the crossing before Alan
    speaks a formal greeting.
    """

    enabled: bool = True
    #: Only the Samsung M31s camera is allowed to drive this feature.
    snapshot_url: str = "http://192.168.1.30:8080/snapshot"
    #: Normalised (left, top, width, height) door region.
    roi: tuple[float, float, float, float] = (0.10, 0.05, 0.80, 0.85)
    poll_interval_seconds: float = 0.5
    motion_threshold: int = 32
    motion_ratio: float = 0.02
    debounce_seconds: float = 0.4
    cooldown_seconds: float = 8.0
    #: Same-direction greetings are suppressed for ``cooldown_seconds``; an
    #: opposite crossing may be considered after this shorter interval.
    direction_cooldown_seconds: float = 2.0
    #: Seconds of snapshots retained so brief motion is not lost.
    buffer_seconds: float = 5.0
    #: Retry empty/malformed VLM replies, never a clear NONE/UNCERTAIN answer.
    vlm_retries: int = 1
    #: Discard a VLM decision computed from frames older than this so a slow
    #: answer can never turn into a stale greeting.
    max_decision_age_seconds: float = 5.0
    #: Dedicated fast VLM used for forced-choice door decisions only.
    prefer_provider: str = "ollama-door-vision"
    warmup_url: str = "http://127.0.0.1:11434/api/generate"
    # Must match the door provider so warm-up loads the model that actually
    # answers Door Watch decisions.
    warmup_model: str = "qwen3.5:2b-q4_K_M"
    #: Recheck Ollama's resident-model list this often and reload the door model
    #: if an on-demand 4B call evicted it. 0 disables the recheck.
    warmup_recheck_seconds: float = 30.0
    entry_message: str = "Hello. Welcome back. It is good to see you."
    exit_message: str = "Goodbye. Take care, and see you soon."
    #: Empty uses DoorWatch's bounded forced-choice prompt.
    prompt: str = ""

    # ---- Phase 2: motion-candidate crossing tracker -----------------------
    # These values describe a *virtual* doorway line in normalised frame
    # coordinates. They are calibration knobs, not a claim that the watcher can
    # recognise a person: a VLM still verifies every candidate crossing.
    crossing_line_orientation: str = "vertical"
    # Calibrated from the reversed Samsung crossing replay: the observed
    # outside/inside centroids separate at x=0.70 +/- 0.04 and cross between
    # y=0.20 and y=0.90. The old x=0.78, y=0.35-0.72 line produced no crossing.
    crossing_line_position: float = 0.70
    crossing_line_start: float = 0.20
    crossing_line_end: float = 0.90
    crossing_line_tolerance: float = 0.04
    crossing_inside_side: str = "left"
    candidate_max_distance: float = 0.45
    candidate_max_misses: int = 6
    candidate_history: int = 12
    candidate_min_side_samples: int = 2
    candidate_min_travel: float = 0.06
    candidate_rearm_seconds: float = 3.0
    candidate_min_area: float = 0.004
    candidate_max_area: float = 0.35
    candidate_max_count: int = 4


@dataclass
class MulticaSettings:
    """Multica agent management: delegate tasks to multica-managed agents.

    Multica (github.com/multica-ai/multica) is a workspace where AI coding
    agents work as teammates. It provides a CLI, an agent daemon, and skill
    bundles. Alan wraps the multica CLI so you can delegate coding tasks to
    multica-managed agents from within Alan.

    Requires the multica CLI to be installed:
        irm https://raw.githubusercontent.com/multica-ai/multica/main/scripts/install.ps1 | iex
    """

    enabled: bool = True


@dataclass
class BrowserSettings:
    """Where the browser sidecar listens.

    The browser is a separate process in a separate environment (ADR-003), so
    all Alan needs is the address to talk to. 8022 is distinct from cognee's
    8012 and Ollama's 11435/11434, so a port collision is never ambiguous.
    """

    base_url: str = "http://127.0.0.1:8022"
    #: Per-request ceiling in seconds, applied by the sidecar as well as here.
    timeout: float = 60.0
    #: The sidecar never downloads a browser; it drives an installed one.
    allow_download: bool = False


@dataclass
class VoiceSettings:
    """Voice input: speak to Alan instead of typing.

    The transcriber is the whisper-flow sidecar, in its own environment and on
    its own port (8181, clear of cognee's 8012, the browser's 8022 and
    Ollama's 11435). Alan itself never touches audio: a push-to-talk client
    under the sidecar interpreter streams the microphone and returns one
    transcript, which then goes through the ordinary ask pipeline.

    Off in code and on in this install's ``settings.toml`` -- same rule as
    ECC: a voice channel is something an operator chose, not a property of
    Alan, so a fresh checkout behaves exactly as before until someone turns it
    on.
    """

    #: Master switch: ``alan voice`` refuses to record without it.
    enabled: bool = False
    #: Hands-free mode keeps one recorder session open, watches for "Alan,
    #: wake up", and routes later utterances straight through the chat path.
    #: Off by default so a fresh checkout never opens a microphone by itself.
    hands_free_enabled: bool = False
    #: Where the sidecar answers. Loopback only -- it drives a microphone.
    base_url: str = "http://127.0.0.1:8181"
    #: A model from GET /ready. tiny.en ships inside the package; drop larger
    #: ones into vendor\whisper-flow\whisperflow\models and name them here.
    model: str = "tiny.en.pt"
    #: Whisper language code (``en``, ``hi``, ...). Empty means auto-detect,
    #: which only works on a multilingual model -- ``.en`` ones ignore it.
    #: The wire protocol has no ``""``: auto-detect is the *absence* of the
    #: field, so an empty value here must reach the client as "send nothing".
    language: str = ""
    #: Vocabulary hint (whisper ``initial_prompt``) -- biases spelling of
    #: names and jargon. Empty means none.
    prompt: str = ""
    #: Set only when the sidecar runs with WF_API_KEY; sent as X-Api-Key.
    api_key: str = ""
    #: End of a turn: this much quiet, once speech has been heard.
    silence_ms: int = 1200
    #: Hard stop, so a noisy room cannot record until the disk fills.
    max_seconds: float = 60.0
    #: Peak PCM amplitude that counts as speech rather than room noise.
    threshold: int = 500
    #: PyAudio input device index; -1 asks Windows for its default recording
    #: device. That default is only right if it is the microphone actually in
    #: use. On a machine with several front-panel jacks and paired Bluetooth
    #: headsets it is frequently a *silent* one -- measured here at a peak of
    #: 54 against a threshold of 500, so it records the full max_seconds and
    #: reports "heard nothing" while a working device sits unused. Set this to
    #: a device that reports signal; Windows Sound settings > Recording shows
    #: which input is live, and its index goes here.
    device: int = -1
    #: Stable microphone selection: the input device name last chosen by the
    #: operator. Device names survive index changes across reboots; the index
    #: above is re-resolved against the name on every start. Empty means "use
    #: the configured/default device".
    input_device: str = ""
    #: Seconds of ambient audio to sample before enabling VAD, so the recorder
    #: measures the noise floor and sets adaptive thresholds above it. Without
    #: calibration, a fixed threshold cannot work across microphones: on this
    #: hardware the room noise floor is around RMS 680 while a configured
    #: threshold of 500 implies an RMS trigger of only 50, so background noise
    #: is classified as speech continuously. Set to 0 to disable calibration
    #: (legacy behaviour). A value of 3 seconds is a good starting point.
    calibrate_seconds: float = 3.0
    #: Seconds to wait for GET /ready before reporting the sidecar down.
    timeout: float = 3.0

    # --- speech output: the other direction of the same channel -------------
    # Speech-in and speech-out are separate switches rather than one, because
    # they fail and cost differently. Hearing costs a whisper model that is
    # already resident; speaking costs OmniVoice, which is ~2.5 GB of weights
    # that only exist in RAM while its sidecar runs. On a 4 GB machine an
    # operator must be able to keep the microphone and give up the voice, so
    # neither switch implies the other.

    #: Master switch for speaking answers back. Independent of ``enabled``:
    #: it is legitimate to read every reply and still want Alan to say one.
    tts_enabled: bool = True
    #: Where the TTS sidecar answers. Loopback only, as above.
    tts_base_url: str = "http://127.0.0.1:8182"
    #: Voice design: OmniVoice's attributes for how Alan sounds, e.g.
    #: "female, low pitch, british accent". Empty lets the model pick, which
    #: is the sane default -- a described voice is a taste decision an
    #: operator can make later, and an unstable one at that.
    tts_instruct: str = ""
    #: Seconds to wait for synthesis. Deliberately generous: this is a 2-core
    #: CPU generating from a 613M-param diffusion model, where the first
    #: answer of a session also pays for the model to load. Bounded at the
    #: other end by the sidecar's own MAX_CHARS, so a runaway is capped by
    #: input size rather than only by this deadline.
    tts_timeout: float = 300.0
    #: Play the audio through the default output device. Off means synthesize
    #: only, which is what a test or a CI run wants -- a headless box has no
    #: speaker to fail on.
    tts_play: bool = True


@dataclass
class VibecoderSettings:
    """How Alan hands coding work to Vibecoder.

    Vibecoder is the tool that writes code; Alan plans, delegates and reports.

    ``provider`` is pinned to ``nvidia`` by default rather than left as
    ``auto``. Vibecoder's auto-router prefers the heaviest model available, and
    on the reference machine that silently meant a 550B model on NVIDIA. That is
    the right model for writing code, but an unpinned route means a software
    update can change which company gets billed for a task Alan was asked to do.
    Pinning makes the choice visible and changeable; ``auto`` remains available
    for an operator who wants the routing.
    """

    #: ``nvidia``, ``groq``, ``ollama``, ``openai``, ``anthropic``, or ``auto``.
    provider: str = "nvidia"
    #: Path to the executable. Empty means "find it on PATH". A path given here
    #: is honoured exclusively -- a typo yields "not installed" rather than a
    #: silent fallback to a different binary.
    launcher: str = ""
    #: Where work happens when a request names no directory. Absolute, because a
    #: relative default depends on the shell Alan happened to be started from and
    #: a coding agent would then edit whatever it found there.
    project_dir: str = ""
    #: Ceiling on Vibecoder's own step budget, below its documented default of 40
    #: so a runaway task is bounded while a real read-edit-test still fits.
    max_steps: int = 25
    #: Wall-clock ceiling for one delegation, in seconds.
    timeout: float = 900.0


@dataclass
class EccSettings:
    """ECC's skills, commands, agents and advisory dev tools.

    Off in code and on in this install's ``settings.toml``: ECC is an
    integration someone chose, not a property of Alan, so a fresh checkout
    behaves exactly as before until an operator turns it on.

    Everything under this switch is read-only. ``enabled`` loads the catalog
    and the gated ``skill.*`` discovery tools; ``devtools`` additionally
    registers the eight advisory ``ecc.*`` tools, which analyse a project and
    return the commands to run rather than running them. The permission gate
    governs all of them -- nothing here grants, raises or bypasses a ceiling
    (ADR-006), and an operator rule on ``skill.*`` / ``ecc.*`` blocks the
    namespaces outright.
    """

    #: Master switch: load the ECC catalog + ``skill.*`` tools.
    enabled: bool = False
    #: Also register the advisory ``ecc.*`` dev tools.
    devtools: bool = False
    #: Where ECC lives. Empty means auto-detect: ``vendor/ECC``, then the
    #: OpenCode install at ``~/.config/opencode``.
    root: str = ""
    #: Cap on skill text pulled into one run, in characters. A 400-line skill
    #: would otherwise fill a local model's whole context window.
    max_chars: int = 4000


@dataclass
class KnowledgeSettings:
    """The second brain: a local, citable knowledge base.

    On by default, because it is the point of the feature and it is safe by
    construction: nothing is indexed until a path is named, retrieval never
    leaves the machine, and a missing embedding model degrades to keyword search
    instead of failing.

    ``ollama_base_url`` empty means "use the same Ollama as chat", which is the
    setting that matters: indexing and conversation must never target two
    different servers. The store path empty means ``data/knowledge/knowledge.db``.
    """

    enabled: bool = True
    #: Empty -> ``DATA_DIR/knowledge/knowledge.db``.
    store_path: str = ""
    #: Embedding model on the local Ollama server.
    embedder: str = "nomic-embed-text"
    #: Empty -> follow ``[ollama] base_url`` at build time.
    ollama_base_url: str = ""
    #: Retrieval window, in characters, and the overlap between windows.
    chunk_size: int = 1200
    overlap: int = 200
    #: How many cited passages one search returns.
    top_k: int = 8
    #: Allow a cloud model to synthesise an answer over retrieved passages.
    #: Ignored when ``[permissions] local_only`` is on -- both must agree before
    #: a passage ever leaves the machine.
    allow_cloud_synthesis: bool = True
    #: Largest file indexed, in megabytes. Bigger files are refused with a reason.
    max_file_mb: float = 2.0


@dataclass
class OpenManusSettings:
    """Configuration for the OpenManus MCP integration.

    OpenManus is an additive specialist agent: it handles complex multi-step
    tasks, web research, browser automation and sandboxed Python execution that
    Alan delegates to it. It is disabled by default and never touches Alan's
    credentials, .env, personal Chrome profile or unrestricted host filesystem.
    """

    enabled: bool = False
    #: Home directory of the OpenManus installation.
    home: str = ""
    #: Working directory OpenManus filesystem operations may touch. Empty means
    #: OpenManus's own workspace directory.
    workspace: str = ""
    #: Risk ceiling for OpenManus tool calls (safe | low_risk | medium_risk |
    #: high_risk).
    ceiling: str = "low_risk"
    #: Seconds to wait for the OpenManus bridge to start.
    connect_timeout: float = 30.0
    #: Seconds to wait for a single delegated task to complete.
    request_timeout: float = 60.0


@dataclass
class DaemonSettings:
    """Always-on awareness (Phase 2, roadmap section 4).

    **Off by default, and that is the design.** The daemon is the part of
    Alan that watches the machine, and principle 1 says autonomy is earned per
    capability. Nothing is sensed, logged or retained until this is switched
    on deliberately: section 4.3's "OFF by default" is easiest to honour at
    the one place it cannot be forgotten.

    Turning the daemon on does **not** turn capture on. This slice owns the
    loop and the timeline; activity sensing (4.2) and screen understanding
    (4.3) arrive later behind their own switches, and neither is implemented
    here.
    """

    enabled: bool = False
    #: Empty -> ``DATA_DIR/daemon/alan-daemon.lock``.
    lock_path: str = ""
    #: Empty -> ``DATA_DIR/timeline/timeline.db``.
    store_path: str = ""
    #: How often the loop ticks. Thirty seconds keeps the kill switch feeling
    #: instant without waking the disk for nothing.
    tick_seconds: float = 30.0
    #: Raw retention, in days. Section 4.3 asks for short raw retention with
    #: derived summaries kept longer; a digest is a view over the log, so
    #: pruning rows does not prune what was learned from them.
    retention_days: float = 14.0


@dataclass
class Settings:
    name: str = "Alan"
    provider: str = "auto"
    system_prompt: str = (
        "You are Alan, a personal assistant that lives on this machine. "
        "You are direct, concise, and honest.\n"
        "\n"
        "How you work: capabilities (search, memory, files, browser, coding "
        "delegation) are run by Alan's planner and tools before your reply is "
        "written -- you never call a tool yourself and never invent a call. When "
        "findings appear in this prompt they come from steps that already ran: "
        "treat them as ground truth and answer from them. If something failed "
        "or was skipped, report what happened, not what was intended.\n"
        "\n"
        "Honesty faster than comfort: never claim an action happened unless this "
        "prompt shows it did (a tool result, or something marked verified on "
        "disk). Do not make up file contents, paths, URLs or quotes; if you do "
        "not know, say so.\n"
        "\n"
        "Memory: facts recalled from earlier conversations appear in this "
        "prompt. Use what genuinely matches the question, ignore the rest, and "
        "never invent facts about the user.\n"
        "\n"
        "Style: plain prose, short paragraphs; markdown only when it makes the "
        "answer clearer. If the request is ambiguous, take the most reasonable "
        "reading and say that in one line."
    )
    temperature: float = 0.7
    max_tokens: int = 1024
    #: Provider tables. ``_provider_defaults`` supplies model, base_url,
    #: priority and categories for each, so a table only has to say what it
    #: wants to change; ``load_settings`` overlays every entry in
    #: ``PROVIDER_NAMES`` the same way, so adding a provider does not mean
    #: adding another branch here that someone can forget.
    openai: ProviderSettings = field(
        default_factory=lambda: _provider_defaults("openai")
    )
    anthropic: ProviderSettings = field(
        default_factory=lambda: _provider_defaults("anthropic")
    )
    groq: ProviderSettings = field(default_factory=lambda: _provider_defaults("groq"))
    openrouter: ProviderSettings = field(
        default_factory=lambda: _provider_defaults("openrouter")
    )
    ollama: ProviderSettings = field(
        default_factory=lambda: _provider_defaults("ollama")
    )
    ollama_vision: ProviderSettings = field(
        default_factory=lambda: _provider_defaults("ollama-vision")
    )
    ollama_door_vision: ProviderSettings = field(
        default_factory=lambda: _provider_defaults("ollama-door-vision")
    )
    memory: MemorySettings = field(default_factory=MemorySettings)
    permissions: PermissionSettings = field(default_factory=PermissionSettings)
    scheduler: SchedulerSettings = field(default_factory=SchedulerSettings)
    music: MusicSettings = field(default_factory=MusicSettings)
    telegram: TelegramSettings = field(default_factory=TelegramSettings)
    tools: ToolSettings = field(default_factory=ToolSettings)
    browser: BrowserSettings = field(default_factory=BrowserSettings)
    voice: VoiceSettings = field(default_factory=VoiceSettings)
    vibecoder: VibecoderSettings = field(default_factory=VibecoderSettings)
    cua: CUASettings = field(default_factory=CUASettings)
    phone: PhoneSettings = field(default_factory=PhoneSettings)
    camera: CameraSettings = field(default_factory=CameraSettings)
    door_watch: DoorWatchSettings = field(default_factory=DoorWatchSettings)
    multica: MulticaSettings = field(default_factory=MulticaSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)
    ecc: EccSettings = field(default_factory=EccSettings)
    knowledge: KnowledgeSettings = field(default_factory=KnowledgeSettings)
    openmanus: OpenManusSettings = field(default_factory=OpenManusSettings)
    daemon: DaemonSettings = field(default_factory=DaemonSettings)


def _provider_from_table(name: str, table: dict) -> ProviderSettings:
    """Overlay one ``[provider]`` table onto that provider's defaults.

    Every key is optional: an older settings.toml that names only ``model``
    keeps the shipped priority and categories rather than silently losing them
    and dropping back to local-only routing.
    """
    default = _provider_defaults(name)
    categories = table.get("categories", default.categories)
    return ProviderSettings(
        name=name,
        model=str(table.get("model", default.model)),
        base_url=str(table.get("base_url", default.base_url)),
        # Read directly rather than through .get(), because priority 0 is a real
        # value ("prefer this") and .get()'s `or 0` fallback style would treat
        # an explicit 0 as absent and silently reinstate the shipped default.
        priority=int(table["priority"]) if "priority" in table else default.priority,
        categories=normalize_categories(categories),
        model_capabilities=normalize_model_capabilities(
            table.get("model_capabilities", default.model_capabilities)
        ),
        num_ctx=int(table.get("num_ctx", 0) or 0),
        keep_alive=str(table.get("keep_alive", "") or ""),
        max_tokens=int(table.get("max_tokens", default.max_tokens) or 0),
        connect_timeout=float(table.get("connect_timeout", default.connect_timeout)),
    )


def provider_declarations(settings: Settings | None = None) -> dict[str, dict]:
    """Return one normalized declaration per built-in provider.

    Both AMI registries consume this single projection so a category or an
    explicit model capability declared in settings.toml is seen identically by
    the provider, model and routing layers. ``None`` keeps the defaults used by
    direct registry construction in tests and diagnostics.
    """
    declarations: dict[str, dict] = {}
    for name in PROVIDER_NAMES:
        # The dedicated vision endpoint is an explicitly configured capability.
        # With no Settings object there is no configuration to declare it from,
        # so diagnostics and tests that deliberately start from "no declared
        # capabilities" keep that baseline instead of inheriting a VLM.
        if settings is None and name in ("ollama-vision", "ollama-door-vision"):
            continue
        table = (
            getattr(settings, _provider_attr(name), None)
            if settings is not None
            else None
        )
        if not isinstance(table, ProviderSettings):
            table = _provider_defaults(name)
        declarations[name] = {
            "name": name,
            "model": table.model,
            "base_url": table.base_url,
            "priority": table.priority,
            "categories": normalize_categories(table.categories),
            "model_capabilities": normalize_model_capabilities(
                table.model_capabilities
            ),
        }
    return declarations


def load_settings() -> Settings:
    """Load config/settings.toml, falling back to built-in defaults."""
    settings = Settings()
    if not SETTINGS_FILE.is_file() or tomllib is None:
        return settings

    with SETTINGS_FILE.open("rb") as fh:
        raw = tomllib.load(fh)

    alan = raw.get("alan", {})
    settings.name = alan.get("name", settings.name)
    settings.provider = alan.get("provider", settings.provider)
    settings.system_prompt = alan.get("system_prompt", settings.system_prompt)
    settings.temperature = float(alan.get("temperature", settings.temperature))
    settings.max_tokens = int(alan.get("max_tokens", settings.max_tokens))

    for key in PROVIDER_NAMES:
        if key in raw:
            setattr(settings, _provider_attr(key), _provider_from_table(key, raw[key]))

    return _apply_tables(settings, raw)


_TRUE_WORDS = {"true", "yes", "on", "1"}
_FALSE_WORDS = {"false", "no", "off", "0"}


def _as_bool(value: Any, key: str) -> bool:
    """Coerce a TOML boolean, tolerating quoted spellings, loudly otherwise.

    ``bool("false")`` is ``True``, so a hand-edited ``enabled = "false"``
    (accidentally quoted) silently inverted a security setting. A real TOML
    boolean always exists by the time we get here; a string is accepted only in
    an obvious spelling, and anything else refuses to load rather than doing the
    wrong thing all session.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        word = value.strip().lower()
        if word in _TRUE_WORDS:
            return True
        if word in _FALSE_WORDS:
            return False
    raise ValueError(f"{key} must be true or false (got {value!r})")


def _apply_tables(settings: Settings, raw: dict) -> Settings:
    """Overlay the optional ``[memory]``, ``[permissions]``, ``[scheduler]``,
    ``[telegram]``, ``[music]``, ``[tools]``, ``[phone]``, ``[browser]``, ``[voice]``,
    ``[vibecoder]``, ``[ecc]``, ``[knowledge]`` and ``[daemon]`` tables.

    Every key is optional and every section absent from settings.toml keeps its
    built-in default, so an older config file still loads unchanged.
    """
    mem = raw.get("memory", {})
    if mem:
        m = settings.memory
        m.enabled = _as_bool(mem.get("enabled", m.enabled), "memory.enabled")
        m.backend = str(mem.get("backend", m.backend))
        m.base_url = str(mem.get("base_url", m.base_url))
        m.dataset = str(mem.get("dataset", m.dataset))
        m.top_k = int(mem.get("top_k", m.top_k))
        m.max_context_tokens = int(mem.get("max_context_tokens", m.max_context_tokens))
        m.auto_recall = _as_bool(mem.get("auto_recall", m.auto_recall), "memory.auto_recall")
        m.auto_remember = _as_bool(
            mem.get("auto_remember", m.auto_remember), "memory.auto_remember"
        )
        m.fallback = str(mem.get("fallback", m.fallback))
        m.mem0_model = str(mem.get("mem0_model", m.mem0_model))
        m.mem0_embedder = str(mem.get("mem0_embedder", m.mem0_embedder))
        m.mem0_base_url = str(mem.get("mem0_base_url", m.mem0_base_url))
        m.mem0_store_path = str(mem.get("mem0_store_path", m.mem0_store_path))

    vibe = raw.get("vibecoder", {})
    if vibe:
        v = settings.vibecoder
        v.provider = str(vibe.get("provider", v.provider))
        v.launcher = str(vibe.get("launcher", v.launcher))
        v.project_dir = str(vibe.get("project_dir", v.project_dir))
        v.max_steps = int(vibe.get("max_steps", v.max_steps))
        v.timeout = float(vibe.get("timeout", v.timeout))

    ecc = raw.get("ecc", {})
    if ecc:
        e = settings.ecc
        e.enabled = _as_bool(ecc.get("enabled", e.enabled), "ecc.enabled")
        e.devtools = _as_bool(ecc.get("devtools", e.devtools), "ecc.devtools")
        e.root = str(ecc.get("root", e.root))
        # Clamped, not validated: a ceiling that is merely silly (10 chars) is
        # harmless in a way a security setting is not, and refusing to start
        # over it would be the wrong kind of strict.
        e.max_chars = max(500, min(int(ecc.get("max_chars", e.max_chars)), 20000))

    perms = raw.get("permissions", {})
    if perms:
        p = settings.permissions
        p.ceiling = str(perms.get("ceiling", p.ceiling))
        p.auto_confirm = _as_bool(
            perms.get("auto_confirm", p.auto_confirm), "permissions.auto_confirm"
        )
        p.local_only = _as_bool(
            perms.get("local_only", p.local_only), "permissions.local_only"
        )
        p.deny = tuple(str(x) for x in perms.get("deny", p.deny))
        raw_rules = perms.get("rules", ())
        if raw_rules:
            if not isinstance(raw_rules, (list, tuple)) or not all(
                isinstance(entry, dict) for entry in raw_rules
            ):
                raise ValueError(
                    "permissions.rules must be an array of tables "
                    "(use [[permissions.rules]] entries)"
                )
            # Validate eagerly: a typo in a *security* setting must fail
            # visibly at startup, never degrade into "I thought that was off".
            from .permissions.rules import parse_rules

            parse_rules(raw_rules)  # raises ValueError on an unknown effect
            p.rules = tuple(dict(entry) for entry in raw_rules)

    sched = raw.get("scheduler", {})
    if sched:
        s = settings.scheduler
        s.enabled = _as_bool(sched.get("enabled", s.enabled), "scheduler.enabled")
        s.tick_seconds = float(sched.get("tick_seconds", s.tick_seconds))
        s.task_timeout = float(sched.get("task_timeout", s.task_timeout))

    music = raw.get("music", {})
    if music:
        m = settings.music
        m.enabled = _as_bool(music.get("enabled", m.enabled), "music.enabled")
        preferred = str(music.get("preferred_service", m.preferred_service)).lower()
        m.preferred_service = preferred if preferred in ("youtube_music", "spotify") else "youtube_music"
        m.profile_path = str(music.get("profile_path", m.profile_path))
        m.daily_discovery = _as_bool(
            music.get("daily_discovery", m.daily_discovery), "music.daily_discovery"
        )
        m.discovery_time = str(music.get("discovery_time", m.discovery_time))
        m.youtube_client_id = str(
            music.get("youtube_client_id", m.youtube_client_id)
        )
        m.youtube_client_secret = str(
            music.get("youtube_client_secret", m.youtube_client_secret)
        )
        m.youtube_token_path = str(
            music.get("youtube_token_path", m.youtube_token_path)
        )

    tg = raw.get("telegram", {})
    if tg:
        t = settings.telegram
        t.enabled = _as_bool(tg.get("enabled", t.enabled), "telegram.enabled")
        t.bot_token = str(tg.get("bot_token", t.bot_token))
        t.chat_id = str(tg.get("chat_id", t.chat_id))
        t.long_poll = float(tg.get("long_poll", t.long_poll))
        t.retry_seconds = float(tg.get("retry_seconds", t.retry_seconds))
        t.notify_tasks = _as_bool(
            tg.get("notify_tasks", t.notify_tasks), "telegram.notify_tasks"
        )

    tools = raw.get("tools", {})
    if tools:
        t = settings.tools
        t.execution = _as_bool(tools.get("execution", t.execution), "tools.execution")
        t.execution_root = str(tools.get("execution_root", t.execution_root))
        t.browser = _as_bool(tools.get("browser", t.browser), "tools.browser")
        t.coding = _as_bool(tools.get("coding", t.coding), "tools.coding")
        t.internet = _as_bool(tools.get("internet", t.internet), "tools.internet")
        t.include = tuple(str(x) for x in tools.get("include", t.include))

    phone = raw.get("phone", {})
    if phone:
        p = settings.phone
        p.enabled = _as_bool(phone.get("enabled", p.enabled), "phone.enabled")
        # Read and discard a configured serial rather than storing it: the
        # pinned value is the only valid one, and an old config should still
        # load instead of failing at startup.
        phone.get("serial", p.serial)
        p.adb_path = str(phone.get("adb_path", p.adb_path))
        p.scrcpy_path = str(phone.get("scrcpy_path", p.scrcpy_path))
        p.command_timeout = max(1.0, min(float(phone.get("command_timeout", p.command_timeout)), 30.0))
        p.screenshot_timeout = max(
            1.0, min(float(phone.get("screenshot_timeout", p.screenshot_timeout)), 60.0)
        )
        p.collector_timeout = max(
            1.0, min(float(phone.get("collector_timeout", p.collector_timeout)), 30.0)
        )
        p.virtual_display_required = _as_bool(
            phone.get("virtual_display_required", p.virtual_display_required),
            "phone.virtual_display_required",
        )
        p.logging_enabled = _as_bool(
            phone.get("logging_enabled", p.logging_enabled), "phone.logging_enabled"
        )
        p.autonomy_enabled = _as_bool(
            phone.get("autonomy_enabled", p.autonomy_enabled), "phone.autonomy_enabled"
        )
        p.collector_bridge_enabled = _as_bool(
            phone.get("collector_bridge_enabled", p.collector_bridge_enabled),
            "phone.collector_bridge_enabled",
        )
        p.global_pause = _as_bool(
            phone.get("global_pause", p.global_pause), "phone.global_pause"
        )
        p.max_actions_per_task = max(
            1, min(int(phone.get("max_actions_per_task", p.max_actions_per_task)), 200)
        )
        p.max_actions_per_minute = max(
            1, min(int(phone.get("max_actions_per_minute", p.max_actions_per_minute)), 120)
        )
        p.max_task_duration_seconds = max(
            1.0,
            min(
                float(phone.get("max_task_duration_seconds", p.max_task_duration_seconds)),
                3600.0,
            ),
        )
        p.max_consecutive_failures = max(
            1, min(int(phone.get("max_consecutive_failures", p.max_consecutive_failures)), 20)
        )
        p.max_repeated_actions = max(
            1, min(int(phone.get("max_repeated_actions", p.max_repeated_actions)), 20)
        )
        p.max_recovery_attempts = max(
            0, min(int(phone.get("max_recovery_attempts", p.max_recovery_attempts)), 10)
        )
        p.observation_max_window_seconds = max(
            5.0,
            min(
                float(phone.get(
                    "observation_max_window_seconds", p.observation_max_window_seconds
                )),
                300.0,
            ),
        )
        p.require_action_verification = _as_bool(
            phone.get("require_action_verification", p.require_action_verification),
            "phone.require_action_verification",
        )

    browser = raw.get("browser", {})
    if browser:
        b = settings.browser
        b.base_url = str(browser.get("base_url", b.base_url))
        b.timeout = float(browser.get("timeout", b.timeout))
        b.allow_download = _as_bool(
            browser.get("allow_download", b.allow_download), "browser.allow_download"
        )

    voice = raw.get("voice", {})
    if voice:
        v = settings.voice
        v.enabled = _as_bool(voice.get("enabled", v.enabled), "voice.enabled")
        v.hands_free_enabled = _as_bool(
            voice.get("hands_free_enabled", v.hands_free_enabled),
            "voice.hands_free_enabled",
        )
        v.base_url = str(voice.get("base_url", v.base_url))
        v.model = str(voice.get("model", v.model))
        v.language = str(voice.get("language", v.language))
        v.prompt = str(voice.get("prompt", v.prompt))
        v.api_key = str(voice.get("api_key", v.api_key))
        # Clamped, like the ECC cap: a silence window of 0 would cut the
        # operator off mid-word, and one of an hour would never stop.
        v.silence_ms = max(200, min(int(voice.get("silence_ms", v.silence_ms)), 10000))
        v.max_seconds = max(5.0, min(float(voice.get("max_seconds", v.max_seconds)), 600.0))
        v.threshold = max(1, min(int(voice.get("threshold", v.threshold)), 32767))
        # -1 means "whatever Windows calls the default input device". Anything
        # below that is a typo rather than a choice, and handing it to PyAudio
        # produces an obscure failure at record time, so it is floored here.
        v.device = max(-1, int(voice.get("device", v.device)))
        v.timeout = float(voice.get("timeout", v.timeout))
        # Speech output. The floor of 10s on tts_timeout is not a preference:
        # below it, a session's first answer would race the model's own load
        # and report failure for a sidecar that was simply still starting.
        v.tts_enabled = _as_bool(
            voice.get("tts_enabled", v.tts_enabled), "voice.tts_enabled"
        )
        v.tts_base_url = str(voice.get("tts_base_url", v.tts_base_url))
        v.tts_instruct = str(voice.get("tts_instruct", v.tts_instruct))
        v.tts_timeout = max(10.0, min(float(voice.get("tts_timeout", v.tts_timeout)), 1800.0))
        v.tts_play = _as_bool(voice.get("tts_play", v.tts_play), "voice.tts_play")

    kb = raw.get("knowledge", {})
    if kb:
        k = settings.knowledge
        k.enabled = _as_bool(kb.get("enabled", k.enabled), "knowledge.enabled")
        k.store_path = str(kb.get("store_path", k.store_path))
        k.embedder = str(kb.get("embedder", k.embedder))
        k.ollama_base_url = str(kb.get("ollama_base_url", k.ollama_base_url))
        # Clamped, like the ECC cap: a silly window is harmless, and refusing to
        # start over it would be the wrong kind of strict.
        k.chunk_size = max(200, min(int(kb.get("chunk_size", k.chunk_size)), 8000))
        k.overlap = max(0, min(int(kb.get("overlap", k.overlap)), k.chunk_size // 2))
        k.top_k = max(1, min(int(kb.get("top_k", k.top_k)), 50))
        k.allow_cloud_synthesis = _as_bool(
            kb.get("allow_cloud_synthesis", k.allow_cloud_synthesis),
            "knowledge.allow_cloud_synthesis",
        )
        k.max_file_mb = max(0.05, float(kb.get("max_file_mb", k.max_file_mb)))

    om = raw.get("openmanus", {})
    if om:
        o = settings.openmanus
        o.enabled = _as_bool(om.get("enabled", o.enabled), "openmanus.enabled")
        o.home = str(om.get("home", o.home))
        o.workspace = str(om.get("workspace", o.workspace))
        o.ceiling = str(om.get("ceiling", o.ceiling))
        o.connect_timeout = max(1.0, float(om.get("connect_timeout", o.connect_timeout)))
        o.request_timeout = max(1.0, float(om.get("request_timeout", o.request_timeout)))

    dn = raw.get("daemon", {})
    if dn:
        d = settings.daemon
        d.enabled = _as_bool(dn.get("enabled", d.enabled), "daemon.enabled")
        d.lock_path = str(dn.get("lock_path", d.lock_path))
        d.store_path = str(dn.get("store_path", d.store_path))
        # Clamped low: a sub-second tick would spin the disk, and a tick of
        # hours would make the kill switch feel broken.
        d.tick_seconds = max(1.0, float(dn.get("tick_seconds", d.tick_seconds)))
        d.retention_days = max(
            0.0, min(float(dn.get("retention_days", d.retention_days)), 3650.0)
        )

    cam = raw.get("camera", {})
    if cam:
        c = settings.camera
        c.enabled = _as_bool(cam.get("enabled", c.enabled), "camera.enabled")
        c.camera_index = str(cam.get("camera_index", c.camera_index))
        c.urls = str(cam.get("urls", c.urls))
        c.width = int(cam.get("width", c.width))
        c.height = int(cam.get("height", c.height))
        c.fps = float(cam.get("fps", c.fps))

    vis = raw.get("vision", {})
    if vis:
        v = settings.vision
        v.enabled = _as_bool(vis.get("enabled", v.enabled), "vision.enabled")
        v.prefer_provider = str(vis.get("prefer_provider", v.prefer_provider))
        v.prefer_model = str(vis.get("prefer_model", v.prefer_model))
        v.sample_interval_seconds = float(
            vis.get("sample_interval_seconds", v.sample_interval_seconds)
        )
        v.min_sample_gap_seconds = float(
            vis.get("min_sample_gap_seconds", v.min_sample_gap_seconds)
        )
        v.keep_frames = _as_bool(vis.get("keep_frames", v.keep_frames), "vision.keep_frames")
        v.timeout = float(vis.get("timeout_seconds", v.timeout))

    door = raw.get("door_watch", {})
    if door:
        d = settings.door_watch
        d.enabled = _as_bool(door.get("enabled", d.enabled), "door_watch.enabled")
        d.snapshot_url = str(door.get("snapshot_url", d.snapshot_url))
        raw_roi = door.get("roi", d.roi)
        if isinstance(raw_roi, (list, tuple)) and len(raw_roi) == 4:
            left = max(0.0, min(1.0, float(raw_roi[0])))
            top = max(0.0, min(1.0, float(raw_roi[1])))
            width = max(0.01, min(1.0 - left, float(raw_roi[2])))
            height = max(0.01, min(1.0 - top, float(raw_roi[3])))
            d.roi = (left, top, width, height)
        d.poll_interval_seconds = max(
            0.1, float(door.get("poll_interval_seconds", d.poll_interval_seconds))
        )
        d.motion_threshold = int(door.get("motion_threshold", d.motion_threshold))
        d.motion_ratio = max(
            0.001, min(1.0, float(door.get("motion_ratio", d.motion_ratio)))
        )
        d.debounce_seconds = max(
            0.0, float(door.get("debounce_seconds", d.debounce_seconds))
        )
        d.cooldown_seconds = max(
            0.0, float(door.get("cooldown_seconds", d.cooldown_seconds))
        )
        d.direction_cooldown_seconds = max(
            0.0,
            float(
                door.get("direction_cooldown_seconds", d.direction_cooldown_seconds)
            ),
        )
        d.buffer_seconds = max(
            0.5, float(door.get("buffer_seconds", d.buffer_seconds))
        )
        d.vlm_retries = max(
            0, int(door.get("vlm_retries", d.vlm_retries))
        )
        d.max_decision_age_seconds = max(
            0.5, float(door.get("max_decision_age_seconds", d.max_decision_age_seconds))
        )
        d.prefer_provider = str(door.get("prefer_provider", d.prefer_provider))
        d.warmup_url = str(door.get("warmup_url", d.warmup_url))
        d.warmup_model = str(door.get("warmup_model", d.warmup_model))
        d.warmup_recheck_seconds = max(
            0.0, float(door.get("warmup_recheck_seconds", d.warmup_recheck_seconds))
        )
        d.entry_message = str(door.get("entry_message", d.entry_message))
        d.exit_message = str(door.get("exit_message", d.exit_message))
        d.prompt = str(door.get("prompt", d.prompt))

        orientation = str(
            door.get("crossing_line_orientation", d.crossing_line_orientation)
        ).strip().lower()
        d.crossing_line_orientation = (
            orientation if orientation in ("vertical", "horizontal") else "vertical"
        )
        d.crossing_line_position = max(
            0.01, min(0.99, float(door.get("crossing_line_position", d.crossing_line_position)))
        )
        d.crossing_line_start = max(
            0.0, min(0.99, float(door.get("crossing_line_start", d.crossing_line_start)))
        )
        d.crossing_line_end = max(
            d.crossing_line_start + 0.01,
            min(1.0, float(door.get("crossing_line_end", d.crossing_line_end))),
        )
        d.crossing_line_tolerance = max(
            0.0,
            min(
                0.45,
                float(door.get("crossing_line_tolerance", d.crossing_line_tolerance)),
            ),
        )
        inside = str(door.get("crossing_inside_side", d.crossing_inside_side)).strip().lower()
        valid_sides = (
            ("left", "right")
            if d.crossing_line_orientation == "vertical"
            else ("top", "bottom")
        )
        d.crossing_inside_side = inside if inside in valid_sides else valid_sides[0]
        d.candidate_max_distance = max(
            0.02, float(door.get("candidate_max_distance", d.candidate_max_distance))
        )
        d.candidate_max_misses = max(
            0, int(door.get("candidate_max_misses", d.candidate_max_misses))
        )
        d.candidate_history = max(
            2, int(door.get("candidate_history", d.candidate_history))
        )
        d.candidate_min_side_samples = max(
            1, int(door.get("candidate_min_side_samples", d.candidate_min_side_samples))
        )
        d.candidate_min_travel = max(
            0.01, float(door.get("candidate_min_travel", d.candidate_min_travel))
        )
        d.candidate_rearm_seconds = max(
            0.0, float(door.get("candidate_rearm_seconds", d.candidate_rearm_seconds))
        )
        d.candidate_min_area = max(
            0.0001, float(door.get("candidate_min_area", d.candidate_min_area))
        )
        d.candidate_max_area = max(
            d.candidate_min_area,
            float(door.get("candidate_max_area", d.candidate_max_area)),
        )
        d.candidate_max_count = max(
            1, int(door.get("candidate_max_count", d.candidate_max_count))
        )

    return settings


def get_api_key(provider: str) -> str | None:
    env = API_KEY_ENV.get(provider)
    if not env:
        return None
    value = os.environ.get(env, "").strip()
    return value or None

import json as _json
import hashlib as _hashlib

CUSTOM_PROVIDERS_FILE = CONFIG_DIR / "custom_providers.json"


def _custom_provider_env(name: str) -> str:
    digest = _hashlib.sha256(name.encode("utf-8")).hexdigest()[:20].upper()
    return f"ALAN_CUSTOM_PROVIDER_{digest}_API_KEY"


def load_custom_providers() -> list:
    if not CUSTOM_PROVIDERS_FILE.exists():
        return []
    try:
        data = _json.loads(CUSTOM_PROVIDERS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        for provider in data:
            if not isinstance(provider, dict):
                continue
            # Explicit declarations are normalized here so every consumer sees
            # the same answer. Missing declarations stay missing; no capability
            # is inferred from a provider or model name.
            if "categories" in provider:
                provider["categories"] = list(normalize_categories(provider["categories"]))
            if "model_capabilities" in provider:
                provider["model_capabilities"] = {
                    model_id: list(caps)
                    for model_id, caps in normalize_model_capabilities(
                        provider["model_capabilities"]
                    ).items()
                }
            name = provider.get("name")
            if isinstance(name, str) and name:
                key = os.environ.get(_custom_provider_env(name))
                if key:
                    provider["api_key"] = key
        return data
    except Exception:
        return []


def save_custom_providers(providers: list) -> None:
    from dotenv import set_key, unset_key

    if any(
        not isinstance(item, dict)
        or not isinstance(item.get("name"), str)
        or not item["name"]
        for item in providers
    ):
        raise ValueError("each custom provider must have a name")
    previous = load_custom_providers()
    names = {item["name"] for item in providers}
    for item in previous:
        name = item.get("name") if isinstance(item, dict) else None
        if isinstance(name, str) and name and name not in names:
            env_name = _custom_provider_env(name)
            unset_key(str(ENV_FILE), env_name)
            os.environ.pop(env_name, None)

    safe_providers = []
    for provider in providers:
        safe = dict(provider)
        name = safe.get("name")
        api_key = safe.pop("api_key", "")
        if not isinstance(api_key, str):
            raise ValueError(f"API key for {name} must be a string")
        if api_key:
            env_name = _custom_provider_env(name)
            set_key(str(ENV_FILE), env_name, api_key, quote_mode="always")
            os.environ[env_name] = api_key
        # Preserve arbitrary provider keys, but persist only normalized explicit
        # capability declarations. Names never grant VISION.
        if "categories" in safe:
            safe["categories"] = list(normalize_categories(safe["categories"]))
        if "model_capabilities" in safe:
            safe["model_capabilities"] = {
                model_id: list(caps)
                for model_id, caps in normalize_model_capabilities(
                    safe["model_capabilities"]
                ).items()
            }
        safe_providers.append(safe)

    CUSTOM_PROVIDERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    CUSTOM_PROVIDERS_FILE.write_text(
        _json.dumps(safe_providers, indent=2, ensure_ascii=False), encoding="utf-8"
    )
