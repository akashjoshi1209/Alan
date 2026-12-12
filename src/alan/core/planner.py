"""Intent detection and execution planning.

The planner turns a request into an explicit :class:`Plan` before anything runs,
so the orchestrator (and the user, via ``alan plan``) can see what is going to
happen. Two implementations share one interface:

* :class:`HeuristicPlanner` — keyword/rule based, needs no model, fully
  deterministic. This is the default so Alan works offline and tests are stable.
* :class:`ModelPlanner` — asks a routed model to classify the request, then
  still falls back to the heuristic result if the model is unavailable.

Both return the same :class:`Plan`, so nothing downstream cares which ran.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ..interfaces.model import ModelCategory, ModelProvider
from ..interfaces.types import RiskLevel, tools_disallowed
from ..tools.opening import looks_like_url

if TYPE_CHECKING:  # pragma: no cover - import cycle avoidance, typing only
    from ..ecc.catalog import EccCatalog, Skill


@dataclass
class Step:
    """One unit of planned work."""

    action: str            # "answer" | "recall" | "search_web" | "code" | ...
    description: str = ""
    arguments: dict = field(default_factory=dict)
    risk: RiskLevel = RiskLevel.SAFE

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "description": self.description,
            "arguments": self.arguments,
            "risk": str(self.risk),
        }


@dataclass
class Plan:
    """What Alan intends to do, and why."""

    goal: str
    steps: list[Step] = field(default_factory=list)
    category: ModelCategory = ModelCategory.GENERAL
    intent: str = "chat"
    complexity: int = 1
    needs_memory: bool = True
    rationale: str = ""
    #: True when the request names a tool whose real result must be shown to
    #: the user. The orchestrator then skips generation: a model cannot be
    #: trusted to restate a backend result it never saw, and must never turn
    #: tool-call syntax into an answer.
    direct_result: bool = False

    def to_dict(self) -> dict:
        return {
            "goal": self.goal,
            "intent": self.intent,
            # Failure paths fabricate a Plan with category=None purely to carry
            # the error; serialising it must not raise.
            "category": self.category.value if self.category is not None else None,
            "complexity": self.complexity,
            "needs_memory": self.needs_memory,
            "rationale": self.rationale,
            "direct_result": self.direct_result,
            "steps": [s.to_dict() for s in self.steps],
        }

    def actions(self) -> list[str]:
        return [s.action for s in self.steps]


#: Plan actions that the planner can emit, mapped to the tool that provides
#: them. Mirrors ``_CAPABILITY_HANDLERS`` in ``orchestrator.py`` but lives here
#: so the planner can filter without importing the orchestrator (which imports
#: the planner, creating a cycle).
_ACTION_TO_TOOL = {
    "search_web": "web.search",
    "open_target": "system.open",
    "analyze_repo": "code.analyze",
    "code": "code.edit",
    "run_tests": "code.test",
    "review_diff": "code.review",
    "vibecoder_delegate": "vibecoder.delegate",
    "vibecoder_inspect": "vibecoder.inspect",
    "vibecoder_report": "vibecoder.report",
    "openmanus_delegate": "openmanus.run_task",
    "schedule_add": "schedule.add",
    "schedule_list": "schedule.list",
    "schedule_remove": "schedule.remove",
    "load_skill": "skill.read",
    "fs_read": "filesystem.read",
    "fs_list": "filesystem.list",
    "system_info": "system.info",
    "fs_write": "filesystem.write",
    "fs_delete": "filesystem.delete",
    "kb_search": "knowledge.search",
    "kb_ingest": "knowledge.ingest",
    "music_taste": "music.taste",
    "music_rate": "music.rate",
    "music_feedback": "music.feedback",
    "music_status": "music.status",
    "music_discover": "music.discover",
    "music_history": "music.history",
    "music_export": "music.export_playlist",
    "music_publish": "music.publish_playlist",
    "music_play": "music.play",
    "music_next": "music.next_track",
    "music_stop": "music.stop",
    "camera.capture_frame": "camera.capture_frame",
    "vision.analyze": "vision.analyze",
    # Explicit, hand-authored plans only: there is no natural-language rule
    # that emits this action. The executor validates its bounded step list.
    "phone_task": "phone.task",
    "memory.remember": "memory.remember",
    "memory.search": "memory.search",
    "web_open": "web.open",
    "forget": "memory.forget",
}


def _filter_steps_for_tools(
    plan: Plan, allowed_tools: frozenset[str] | None
) -> Plan:
    """Return ``plan`` with any step naming a tool outside ``allowed_tools``
    replaced by an ``answer`` step.

    Steps whose action is not in ``_ACTION_TO_TOOL`` (e.g. ``answer``) are
    left untouched because they do not need a tool. When ``allowed_tools`` is
    ``None`` the plan is returned unchanged.
    """
    if allowed_tools is None:
        return plan

    filtered_steps: list[Step] = []
    blocked = False
    for step in plan.steps:
        tool = _ACTION_TO_TOOL.get(step.action)
        if tool is not None and tool not in allowed_tools:
            blocked = True
            filtered_steps.append(
                Step(
                    "answer",
                    f"{step.description} (tool {tool!r} not authorized)",
                    {"query": step.arguments.get("query", ""), "refused": tool},
                    RiskLevel.SAFE,
                )
            )
        else:
            filtered_steps.append(step)

    return Plan(
        goal=plan.goal,
        steps=filtered_steps,
        category=plan.category,
        intent=plan.intent,
        complexity=plan.complexity,
        needs_memory=plan.needs_memory,
        rationale=plan.rationale,
        #: Keep ``direct_result`` when the plan was originally direct: a blocked
        #: step is rendered as a deterministic refusal by the orchestrator's
        #: direct branch rather than falling through to the model (which would
        #: echo raw tool-call syntax).
        direct_result=plan.direct_result,
    )


class Planner(ABC):
    """Turns a request into a plan."""

    name: str = "planner"

    @abstractmethod
    def plan(
        self,
        request: str,
        *,
        context: str = "",
        allowed_tools: frozenset[str] | None = None,
    ) -> Plan:
        """Produce a plan. Must not raise for ordinary ambiguity.

        ``allowed_tools``, when provided, restricts which tools the plan may
        reference; steps naming tools outside the list are replaced with
        ``answer`` steps by :meth:`_filter_steps_for_tools`.
        """


# -- heuristics -----------------------------------------------------------
#: Information-seeking requests that need the outside world. Deliberately narrow:
#: a bare "what is" matches ordinary reasoning questions ("what is 2 + 2"), so
#: misclassifying those as research would send a math question to a web search.
_RESEARCH = re.compile(
    r"\b(search|look up|find out|research|latest|news|docs|documentation|"
    r"price|weather|release notes|who is|who was|when did|when is|"
    r"what(?:'s| is) the (?:latest|current|new|best|first|price of)|"
    r"compare|versus|vs\.?)\b",
    re.I,
)
#: Mentions code, a repository or a test suite at all.
_CODING = re.compile(
    r"\b(fix|bug|debug|refactor|implement|add a|write a|test|compile|"
    r"rename|typo|patch|repo|repository|codebase|function|class)\b",
    re.I,
)
#: Asks for the code to *change*. Without one of these the plan is read-only:
#: a request to "find the test command" must not propose editing a file, however
#: good the model is at guessing what to change.
_CODING_CHANGE = re.compile(
    r"\b(fix|debug|refactor|implement|add|remove|delete|rename|update|"
    r"rewrite|migrate|replace|patch|upgrade|introduce|clean up|tidy|"
    r"write|create|change|edit|correct|port)\b",
    re.I,
)
#: Explicit OpenManus delegation. Requires an explicit naming ("use OpenManus")
#: so ordinary research and coding still use Alan's own tools. Complex
#: multi-step external tasks (research with comparison, browser navigation,
#: sandboxed Python) can also be routed here when OpenManus is enabled.
_OPENMANUS = re.compile(
    r"\b(openmanus|delegate to openmanus|use openmanus|openmanus agent|"
    r"openmanus run|run via openmanus)\b",
    re.I,
)
_OPENMANUS_NEGATION = re.compile(
    r"\b(?:do\s+not|don't|never|not|no)\b.{0,80}?\bopenmanus\b"
    r"|\bopenmanus\b.{0,80}?\b(?:do\s+not|don't|never|not|no)\b", re.I
)
#: Names Vibecoder directly. Checked before :data:`_CODING` so an explicit "ask
#: vibecoder to ..." is never reworded into something else.
_VIBECODER = re.compile(
    r"\b(vibecoder|vibe ?coder|my coding agent|use the coder)\b", re.I
)
_VIBECODER_NEGATION = re.compile(
    r"\b(?:do\s+not|don't|never|not|no)\b.{0,80}?\bvibecoder\b"
    r"|\bvibecoder\b.{0,80}?\b(?:do\s+not|don't|never|not|no)\b", re.I
)
#: Negation can appear before ("do not use VibeCoder") or after
#: ("VibeCoder is not allowed") the name. Both must block delegation.
#: "read math.js and tell me what it does" is a request to *read code*, not to
#: chat. It matched nothing above, so it degraded to ``intent=chat`` and the file
#: was never opened -- the user asked to be shown a file and got an opinion about
#: it from a model that could not see it.
#:
#: Deliberately narrow. A verb alone is far too broad ("read the docs" is a
#: web search, "explain this function" may be an ordinary question), so the match
#: requires a filename with a real source extension within a short distance of the
#: verb. That is what makes it safe: the pattern matches *a file*, not a topic.
#:
#: Named extensions only. ``\w+\.\w+`` would match "config.yaml.example" and, far
#: worse, "e.g." and "i.e." -- a request to explain a term would send Alan to a
#: file named after it.
_CODE_READ = re.compile(
    r"\b(read|open|look\s+at|show|explain|describe|walk\s+me\s+through|"
    r"summari[sz]e|review|check)\b[^.?!\n]{0,40}?"
    r"[\w./\\-]+\.(?:py|js|mjs|cjs|ts|tsx|jsx|java|kt|go|rs|rb|php|c|h|cc|cpp|"
    r"hpp|cs|swift|kt|sh|ps1|bat|sql|html|css|scss|vue|svelte|json|yaml|yml|"
    r"toml|ini|cfg|env|md|txt)\b",
    re.I,
)
_MEMORY = re.compile(
    r"\b(remember|recall|forget|my preference|i prefer|note that|"
    r"what do you know|do you remember|"
    r"long.?term memory|short.?term memory|my memory)\b",
    re.I,
)
#: Memory write intent: explicitly storing something to Alan's memory store.
#: Requires a store/keep verb within 40 chars of "memory" to avoid matching
#: "computer memory", "memory leak", etc.
_MEMORY_WRITE = re.compile(
    r"\b(save|store|write|keep|record|log)\b.{0,40}?\bmemory\b", re.I
)
#: Memory search intent: explicitly searching Alan's memory store.
_MEMORY_SEARCH = re.compile(
    r"\b(search|find|look up|recall|retrieve)\b.{0,40}?\bmemory\b", re.I
)
#: Natural-language recall of a personal preference or fact: "What is my
#: favorite editor?", "What's my preferred terminal?", "Do you know my
#: timezone?". These are questions about previously stored personal facts,
#: not requests for general advice. The pattern requires a question starter,
#: a possessive ("my" / "the user's"), and a preference word within a short
#: distance, so it does not match every question containing "my" or "favorite"
#: (e.g. "what is my test command?" is not a memory recall).
_MEMORY_RECALL = re.compile(
    r"\b(?:what(?:'s| is| are)|do you (?:know|remember)|can you (?:tell|remember))\b"
    r"[^.?!\n]{0,50}?\b(?:my|the user'?s)\b"
    r"[^.?!\n]{0,40}?\b(?:favorite|preferred|prefer|timezone|editor|terminal|"
    r"shell|color|colour|theme|language|font|pronoun|pronouns)\b",
    re.I,
)
# Music is intentionally recognised before general research/opening.  These
# phrases describe an action in the user's player, not a request for a web
# article about music.
_MUSIC_TASTE = re.compile(r"\b(?:start|begin|take|do|cancel|stop)\b[^.?!]{0,30}\b(?:music )?taste test\b|\btaste test\b", re.I)
_MUSIC_RATE = re.compile(
    r"\b(?:i\s+(?:love|hate|dislike)\s+(?:this\s+)?(?:song|track)|"
    r"(?:this|that)\s+(?:song|track)[^.?!]{0,30}\b(?:love|like|hate|dislike)\b|"
    r"(?:love|like|hate|dislike)\b[^.?!]{0,60}\b(?:song|track|album)\b)", re.I
)
_MUSIC_PLAY = re.compile(r"\b(?:play|put on|listen to|spin|blast)\b[^.?!]{0,150}\b(?:music|song|songs|something|track|tracks|playlist|playlists|artist|artists|album|albums|this|some|good|great|new)\b|\bplay\s+music\b|\bmusic\s+please\b|\bplay\s+something\b", re.I)
_MUSIC_DISCOVER = re.compile(r"\b(?:find|discover|recommend|show me)\b[^.?!]{0,60}\b(?:new music|new releases?|music)\b", re.I)
_MUSIC_HISTORY = re.compile(
    r"\b(?:show|list|view|see)\b[^.?!]{0,40}\b(?:music|listening|played)\s+history\b"
    r"|\bmy\s+(?:music|listening)\s+history\b",
    re.I,
)
_MUSIC_EXPORT = re.compile(
    r"\b(?:export|save|create)\b[^.?!]{0,40}\b(?:music\s+)?(?:playlist|m3u)\b",
    re.I,
)
_MUSIC_PUBLISH = re.compile(
    r"\b(?:create|make|publish)\b[^.?!]{0,80}\bplaylist\b",
    re.I,
)
_MUSIC_STATUS = re.compile(r"\b(?:music (?:taste|profile|preferences)|what music do i like)\b", re.I)
#: Negation can appear before ("do not play music") or after ("music is not
#: allowed") the music keyword. Both must block music intent.
_MUSIC_NEGATION = re.compile(
    r"\b(?:do\s+not|don't|never|not|no)\b.{0,80}?\b(?:play|discover|find|recommend|music|song|songs)\b"
    r"|\b(?:play|discover|find|recommend|music|song|songs)\b.{0,80}?\b(?:do\s+not|don't|never|not|no)\b",
    re.I,
)
#: "stop the music" / "stop music" → stop the current session.
_MUSIC_STOP = re.compile(r"\b(?:stop|halt)\b[^.?!]{0,30}\bmusic\b", re.I)
#: "play next song" / "next song" / "skip this song" → skip to next track.
_MUSIC_NEXT = re.compile(
    r"\b(?:next|skip)\b[^.?!]{0,30}\b(?:song|track|music)\b"
    r"|\bplay\s+next\b"
    r"|\bskip\s+(?:this\s+)?(?:song|track)\b",
    re.I,
)
#: A request to do something *later*, on a schedule. Checked before the memory
#: intent, because "remember to water the plants every day" is an instruction
#: to schedule -- not a fact about the user to store -- and before research,
#: because "check the news every morning" is one recurring task, not one search.
#:
#: Deliberately explicit about time: every alternative carries a recurrence
#: word (every/daily/weekly) or a clock time. A bare "every" inside prose
#: ("every time I do this") is not a schedule, so it must be followed by a unit.
_SCHEDULE = re.compile(
    r"\b(?:schedule|scheduled|scheduling|reschedule|unschedule|"
    r"set (?:up )?(?:a )?(?:reminder|alarm)|make an? (?:reminder|alarm))\b"
    r"|\bremind\s+(?:me|you)\b[^.?!]{0,80}?\b(?:every|at\s+\d|tomorrow|tonight|"
    r"later|in\s+\d+\s*(?:minutes?|hours?|days?)|this\s+"
    r"(?:morning|afternoon|evening|night)|\d{1,2}:\d{2}|\d{1,2}\s*(?:am|pm))\b"
    r"|\beach\s+(?:\d+\s*)?(?:minute|hour|day|week|month)\b"
    r"|\b(?:once|twice)\s+a\s+(?:second|minute|hour|day|week|month)\b"
    r"|\bevery\s+(?:\d+\s*)?(?:seconds?|minutes?|hours?|days?|weeks?|months?|"
    r"mornings?|afternoons?|evenings?|nights?|noon|midnight)\b"
    r"|\b(?:daily|weekly)\s+at\s+\d"
    r"|\bat\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)\b[^.?!]{0,40}?\bremind\b",
    re.I,
)
#: Explicit cancellation of a scheduled thing. Separate from _SCHEDULE so the
#: verb decides add vs remove rather than trying to infer it later.
_SCHEDULE_CANCEL = re.compile(
    r"\b(?:stop|cancel|remove|delete|drop|disable)\b[^.?!]{0,40}?"
    r"\b(?:reminders?|alarms?|schedule|scheduled task|recurring task|"
    r"the (?:daily|weekly|recurring) task)\b",
    re.I,
)
#: "what's my schedule" / "list my scheduled tasks" -- a request to *see* the
#: schedule rather than add to it. Only a few explicit viewing verbs count, and
#: "add X to my schedule" is excluded by the negative lookahead so the common
#: phrasing of *creating* something is never read as a request for a list.
_SCHEDULE_LIST = re.compile(
    r"\b(?:list|show|what(?:'s| is| are)|print|check|see)\b"
    r"(?:\s+\w+){0,3}\s+(?:my\s+|the\s+)?schedule\b"
    r"|\bmy (?:scheduled tasks|reminders|schedule)\b"
    r"(?!\s+(?:add|to))",
    re.I,
)
#: The timing phrase inside a schedule request, so the remainder can become the
#: task payload. Order matters: anchored forms ("every day at 07:30") must be
#: tried before the unanchored ones ("every day") or the anchor is swallowed by
#: the shorter match and the task drifts. 24-hour times need no am/pm suffix --
#: "at 07:30" is a real reading and refusing it would strand every user who
#: does not say "7:30 in the evening".
_WHEN = re.compile(
    r"(?:"
    r"every\s+\d+\s*(?:minutes?|hours?|days?|weeks?|months?)"
    r"|every\s+(?:day|week)(?:\s+at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?)?"
    r"|(?:daily|weekly)(?:\s+at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?)?"
    r"|(?:tomorrow|today)\s+at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?"
    r"|at\s+(?:\d{1,2}:\d{2}|\d{1,2}\s*(?:am|pm))\b"
    r"|\b\d{1,2}:\d{2}\s*(?:am|pm)?\b"
    r"|(?:every|each)\s+(?:second|minute|hour|day|week|month)s?"
    r"|(?:every|each)\s+(?:morning|noon|afternoon|evening|night|midnight)"
    r"|(?:once|twice)\s+a\s+(?:second|minute|hour|day|week|month)"
    r"|in\s+\d+\s*(?:minutes?|hours?|days?|weeks?)"
    r"|\b(?:daily|weekly)\b"
    r")",
    re.I,
)
#: A request to *show* the user something, as opposed to being told about it.
#: Anchored to the start of the request because "open" is also an ordinary verb
#: mid-sentence, and an unanchored match would hijack unrelated asks.
#:
#: ``start`` and ``run`` are included but qualified below: "start the server" and
#: Politeness that may precede the verb. "please" was the only one, so "can you
#: open calc" -- an extremely ordinary way to ask -- was not recognised as a
#: request to open anything. Each form here is unambiguously a request wrapper:
#: none of them can begin a sentence that is *about* opening rather than asking
#: for it.
_OPEN_POLITE = (
    r"(?:please\s+"
    r"|(?:can|could|would|will)\s+you\s+(?:please\s+)?"
    r"|i\s+(?:need|want)\s+you\s+to\s+"
    r"|i'?d\s+like\s+you\s+to\s+"
    r"|let'?s\s+|lets\s+)?"
)
_OPEN_VERB = re.compile(
    r"^(?P<polite>" + _OPEN_POLITE + r")"
    r"(?:open|launch|start|run|browse\s+to|go\s+to|visit|navigate\s+to|pull\s+up)"
    r"\b\s*(?P<target>.*)$",
    re.I,
)
#: Words that end the application name; what follows is a second request.
_OPEN_STOP = {
    "and", "then", "so", "because", "but", "tell", "show", "explain", "summarise",
    "summarize", "what", "why", "how", "who", "when", "describe", "read", "me",
}
#: Politeness and filler, stripped from either end of the name.
_OPEN_FILLER = {
    "please", "for", "me", "now", "thanks", "thank", "ok", "okay", "the", "a",
    "an", "my", "up", "just", "right", "app", "application", "website", "site",
    "page", "link",
}
#: A leading article is the difference between "open the file explorer" (an
#: application) and "run the tests" / "open the door" (ordinary English). It
#: cannot be resolved from spelling, so for these the target is only accepted as
#: an application when the operating system confirms one by that name.
_OPEN_DETERMINERS = {"the", "a", "an", "my", "our", "this", "that", "some", "your"}


def _is_launchable(target: str) -> bool:
    """Ask the operating system whether ``target`` is a program it can start.

    Only ever consulted for determiner-led requests, where spelling cannot decide
    ("open the file explorer" is an application, "run the tests" is not). The
    trade-off is deliberate and worth stating: a false negative ("open the
    youtube") falls through to a conversational answer, which is merely
    unhelpful, whereas a false positive ("run the tests") hijacks an engineering
    command and tries to launch a program named "tests". Refusing when unsure is
    the cheaper error.

    An *assumed* answer counts as unsure. :func:`alan.tools.opening.resolve`
    falls back to reading a bare word as a website name, so "tests" comes back
    as ``tests.com``. Treating that as evidence would defeat the entire check --
    it would confirm that every English noun is an application, since a name
    suffixed with ``.com`` always parses. Only a real hit counts.

    Anything unexpected -- a non-Windows host, no registry, an import failure --
    answers permissively, so this can only ever add open intents, never remove
    them for a reason other than a definite "not a program".
    """
    if not target:
        return False
    try:
        from ..tools.opening import resolve
    except Exception:  # noqa: BLE001 - never fail planning over this
        return True
    try:
        found = resolve(target)
    except (FileNotFoundError, ValueError):
        return False
    except Exception:  # noqa: BLE001 - platform or permission problem
        return True
    if isinstance(found, dict):
        if found.get("assumed"):
            return False
        if found.get("kind") == "shortcut":
            return Path(found.get("path", "")).stem.casefold() == target.casefold()
    return True


#: Leading connectives that join two requests: "open cmd and then start
#: vibecoder", "open x, then open y". :func:`_open_target` anchors its verb at the
#: start of the string, so these words would otherwise stop the second request
#: from being recognised -- and the whole point of the second attempt is that it
#: *is* a second request.
#:
#: Stripped only when re-parsing a remainder. The original wording is what the
#: ``answer`` step receives, so "open youtube and tell me what it is" still asks
#: its question in the user's own words.
_CONNECTIVE = re.compile(
    r"^(?:and(?:\s+then)?|then|also|plus|after\s+that|next|,\s*)\s+", re.I
)


#: A path ending in a source extension. "open src/core/planner.py" used to be
#: planned as a launch, which is wrong twice over: the OS cannot start it, and the
#: user plainly wants it *read*. Checked against the path's own extension rather
#: than the whole request, so "open notepad and read notes.txt" still opens
#: Notepad -- only a target that is itself a file is diverted.
_SOURCE_FILE = re.compile(
    r"\.("
    r"py|pyi|js|mjs|cjs|ts|tsx|jsx|java|kt|go|rs|rb|php|c|h|cc|cpp|hpp|cs|"
    r"swift|sh|ps1|bat|cmd|sql|html|css|scss|vue|svelte|json|yaml|yml|toml|"
    r"ini|cfg|conf|xml|md|txt|log|env"
    r")$",
    re.I,
)


def _looks_like_source(target: str) -> bool:
    """Whether ``target`` names a file to read rather than a program to start."""
    if not target or " " in target.strip():
        # A multi-word target is a name, not a path. "open visual studio code"
        # contains no dot anyway, but "open my notes.txt" is ambiguous and
        # launching the reader is the safer guess for anything with a space.
        return False
    return bool(_SOURCE_FILE.search(target.strip()))


def _strip_connective(text: str) -> str:
    """Remove joiners that precede a second request. Repeat, to allow two."""
    out = text.strip()
    while True:
        stripped = _CONNECTIVE.sub("", out, count=1)
        if stripped == out:
            return out
        out = stripped


def _music_query(text: str) -> str:
    """Keep the useful subject while removing the conversational command."""
    query = re.sub(
        r"\b(?:please|can you|could you|would you|find|discover|recommend|"
        r"show me|play|put on|listen to|spin|blast|good|great|new|"
        r"some|something|music|songs?|tracks?|artists?|albums?|playlists?|"
        r"new releases?|for me|i like|that i like)\b",
        " ", text, flags=re.I,
    )
    query = re.sub(r"\s+", " ", query).strip()
    return query or "music"


def _music_plan(action: str, description: str, arguments: dict, intent: str,
                *, risk: RiskLevel = RiskLevel.SAFE) -> Plan:
    return Plan(
        goal=description,
        steps=[Step(action, description, arguments, risk)],
        category=ModelCategory.FAST,
        intent=intent,
        complexity=1,
        needs_memory=False,
        rationale="request is for the local music concierge",
    )


# -- whole-device filesystem requests ---------------------------------------
#: Tokeniser for path-shaped requests: a double-quoted run, a single-quoted
#: run, or a bare word. Quoted tokens are taken innermost-first so a path with
#: spaces survives ("read \"my notes/today.txt\"").
_FS_TOKEN = re.compile(r'"[^"\n]+"|\'[^\']+\'|\S+')
#: A path's file extension. Separates "read D:/work/notes" (a directory, so a
#: listing) from "read D:/work/notes.txt" (a file, so a read).
_FS_EXT = re.compile(r"\.\w{1,6}$")
#: Namespaced tool names look like filenames to ``_FS_EXT`` ("filesystem.read"
#: ends in ".read"). They are instructions, never the path being operated on.
_TOOL_NAME_TOKEN = re.compile(
    r"^(?:filesystem|memory|web|system|shell|code|browser|app|vibecoder)"
    r"\.[A-Za-z_]+$",
    re.I,
)


def _fs_path(text: str, *, allow_filename: bool = False) -> str | None:
    """First path-shaped token in ``text``, or ``None``.

    A path has to carry a separator or a drive letter, so ordinary nouns are
    never mistaken for one: "delete the old database and refactor the api"
    names no file, while "read D:/work/notes.txt" does. ``allow_filename``
    additionally accepts a bare filename such as ``notes.txt`` -- only the
    write and delete forms ask for it, because there the file itself is what
    is being named.
    """
    for match in _FS_TOKEN.finditer(text or ""):
        raw = match.group(0)
        if len(raw) >= 2 and raw[0] in "\"'" and raw[-1] == raw[0]:
            token = raw[1:-1]
        else:
            token = raw.strip()
        # Trailing sentence punctuation: "open D:/notes.txt." is one path,
        # not a path ending in a period.
        token = token.rstrip(".,;:!?)]}")
        if not token or "://" in token or _TOOL_NAME_TOKEN.fullmatch(token):
            continue
        if re.match(r"^[A-Za-z]:[/\\]", token):
            return token
        if token.startswith(("/", "\\", "~", "./", "../")):
            return token
        if "\\" in token:
            return token
        if "/" in token and (_FS_EXT.search(token) or token.count("/") > 1):
            return token
        if allow_filename and _FS_EXT.search(token):
            return token
    return None


def _fs_abs(target: str) -> bool:
    """Whether ``target`` is absolute: a drive, UNC, rooted or home path."""
    return bool(re.match(r"^(?:[A-Za-z]:|~|[/\\])", (target or "").strip()))


#: "list the files in D:/work" -- a directory listing, not a file read. The
#: verb must lead, and everything but the bare ``ls``/``dir`` needs the noun,
#: so "read the file notes.txt" falls through to a read instead.
_FS_LIST_VERB = re.compile(
    r"^\s*(?:please\s+|(?:can|could|would|will)\s+you\s+(?:please\s+)?)?"
    r"(?P<verb>list|show(?:\s+me)?|ls|dir|read)\b(?P<rest>.*)$",
    re.I | re.S,
)
_FS_LIST_NOUN = re.compile(
    r"^\s*(?:the\s+|some\s+|my\s+|all\s+|a\s+|of\s+)*"
    r"(?:files|directories|directory|dirs?|folders?|contents?)\b(?P<rest>.*)$",
    re.I | re.S,
)
#: The verbs that ask for a file's *contents*. Deliberately not "open": that
#: verb belongs to the launcher branch above, which only overrules us for
#: relative source paths.
_FS_READ_VERB = re.compile(r"\b(?:read|cat|type|print|show\s+me)\b", re.I)
#: Form A of a write: a path between the verb and the content marker. The
#: region excludes newlines only -- a path contains dots ("a.txt"), so a
#: sentence-punctuation class here would refuse to span the very thing it is
#: looking for. It stays length-bounded so a stray "with" far away cannot turn
#: an unrelated sentence into a write.
_FS_WRITE_WITH = re.compile(
    r"\b(?:create|write|make|save)\b(?P<mid>[^\n]{0,120}?)"
    r"\b(?:with|containing)(?:\s+content)?\s+(?P<content>[^\n]+)",
    re.I,
)
#: Form B of a write: the content first, the path in the tail.
_FS_WRITE_TO = re.compile(
    r"\b(?:write|put|save)\b(?P<content>[^\n]+?)\s+to\s+(?P<tail>[^\n]+)$",
    re.I,
)
#: Delete is gated on the *tool* being named, never on the bare verb: a chat
#: request about deleting things must not become a destructive plan.
_FS_DELETE = re.compile(r"\b(?:filesystem|fs)\s*\.\s*delete\b", re.I)


def _fs_list_target(text: str) -> str | None:
    """Directory a listing request names, ``None`` when it is not one."""
    match = _FS_LIST_VERB.match(text)
    if not match:
        return None
    verb = match.group("verb").lower()
    rest = match.group("rest")
    if verb not in ("ls", "dir"):
        noun = _FS_LIST_NOUN.match(rest)
        if noun is None:
            return None
        rest = noun.group("rest")
    rest = re.sub(r"^(?:\s+)(?:in|of|at|under|from)\s+", "", rest.strip(),
                  flags=re.I).strip()
    path = _fs_path(rest)
    if path is not None:
        return path
    tokens = rest.split()
    return tokens[0] if len(tokens) == 1 else "."


def _fs_plan(step: str, description: str, args: dict, *, risk: RiskLevel,
             category: ModelCategory, needs_memory: bool,
             rationale: str) -> Plan:
    """A single-step plan that performs one filesystem operation."""
    return Plan(
        goal=description,
        steps=[Step(step, description, dict(args), risk)],
        category=category,
        intent="filesystem",
        complexity=1,
        rationale=rationale,
        needs_memory=needs_memory,
    )


def _filesystem_plan(text: str) -> Plan | None:
    """Route a whole-device file request to the filesystem tools, or ``None``.

    Every form is gated on something concrete -- a path for read and list, a
    path *and* content for write, an explicitly-named tool for delete -- so
    prose that merely mentions files ("write a test for the cache", "delete
    the old database and refactor the api") keeps its original intent.
    """
    # -- delete: only an explicitly-named tool call ------------------------
    named = _FS_DELETE.search(text)
    if named:
        path = _fs_path(text[named.end():], allow_filename=True)
        if path:
            return _fs_plan(
                "fs_delete", f"Delete {path}", {"path": path},
                risk=RiskLevel.HIGH_RISK, category=ModelCategory.FAST,
                needs_memory=False,
                rationale="request names filesystem.delete and a path",
            )

    # -- list: before read, so "read the files in D:/work" lists ------------
    listed = _fs_list_target(text)
    if listed is not None:
        return _fs_plan(
            "fs_list", f"List files in {listed}", {"path": listed},
            risk=RiskLevel.SAFE, category=ModelCategory.FAST,
            needs_memory=False,
            rationale="request asks for the contents of a directory",
        )

    # -- write: a path plus the content to put there ------------------------
    written = _FS_WRITE_WITH.search(text)
    if written:
        path = _fs_path(written.group("mid"), allow_filename=True)
        if path:
            content = written.group("content").strip()
            return _fs_plan(
                "fs_write", f"Write {path}", {"path": path, "content": content},
                risk=RiskLevel.LOW_RISK, category=ModelCategory.FAST,
                needs_memory=False,
                rationale="request names a file and the content to write",
            )
    written = _FS_WRITE_TO.search(text)
    if written:
        path = _fs_path(written.group("tail"), allow_filename=True)
        if path:
            content = written.group("content").strip()
            return _fs_plan(
                "fs_write", f"Write {path}", {"path": path, "content": content},
                risk=RiskLevel.LOW_RISK, category=ModelCategory.FAST,
                needs_memory=False,
                rationale="request names content and a file to write it to",
            )

    # -- read: an actual path, and a path without an extension is a folder --
    if _FS_READ_VERB.search(text):
        path = _fs_path(text)
        if path:
            if not _FS_EXT.search(path):
                return _fs_plan(
                    "fs_list", f"List files in {path}", {"path": path},
                    risk=RiskLevel.SAFE, category=ModelCategory.FAST,
                    needs_memory=False,
                    rationale="request reads a path that names a directory",
                )
            return _fs_plan(
                "fs_read", f"Read {path}", {"path": path},
                risk=RiskLevel.SAFE, category=ModelCategory.GENERAL,
                needs_memory=True,
                rationale="request reads a file at an explicit path",
            )
    return None


#: Finds the first URL-like token anywhere in a request string. Used to route
#: "read https://example.com"-style requests to web.open even when the verb is
#: not in _OPEN_VERB.
_URL_IN_TEXT = re.compile(r'https?://[^\s<>"\']+', re.I)


def _url_in_text(text: str) -> str | None:
    """Return the first URL found in ``text``, or ``None``.

    Strips trailing sentence punctuation and verifies the candidate looks like
    a URL (not a local path with a drive letter, etc.).
    """
    match = _URL_IN_TEXT.search(text or "")
    if not match:
        return None
    url = match.group(0).rstrip(".,;:!?")
    if looks_like_url(url):
        return url
    return None


#: Explicit, namespaced tool requests. A user who writes ``filesystem.list``
#: has named the exact capability; inferring "chat" from the surrounding prose
#: and letting the model invent tool-call JSON is what produced the raw
#: ``{"tool": ...}`` answers this map prevents.
_EXPLICIT_TOOL_PATTERNS = {
    "filesystem.list": r"\bfilesystem\s*\.\s*list\b",
    "filesystem.read": r"\bfilesystem\s*\.\s*read\b",
    "memory.remember": r"\bmemory\s*\.\s*remember\b",
    "memory.search": r"\bmemory\s*\.\s*search\b",
    "web.open": r"\bweb\s*\.\s*open\b",
    "system.info": r"\bsystem\s*\.\s*info\b",
    "vision.analyze": r"\bvision\s*\.\s*analyze\b",
}
_NEARBY_NEGATION = re.compile(
    r"\b(?:do\s+not|don't|never|not|no)\b[^.?!\n]*$", re.I
)

#: Narrow on-demand camera trigger. A question about what is in front of the
#: camera is not the same as "see the schedule" or "look up the docs", so the
#: cue words must be paired with a camera/phone-cam noun or an unambiguous
#: "what do you see"/"in front of you" construction. This is the only prose
#: path that can invoke the camera; continuous vision stays disabled.
_VISION_REQUEST_PATTERN = (
    r"(?:\b(?:what\s+do\s+you\s+see|what\s+can\s+you\s+see|"
    r"what(?:'s|\s+is)\s+in\s+front\s+of\s+(?:you|us|the\s+camera))\b"
    r"|\b(?:see|look|watch|show|describe)\b[^.?!\n]*"
    r"\b(?:camera|webcam|web[\s-]?cam|phone[\s-]?cam|iriun|"
    r"in\s+front\s+of\s+(?:you|us)|what\s+you\s+see)\b)"
)


def _tool_named(text: str, pattern: str) -> bool:
    """Whether ``pattern`` occurs as an affirmative, non-negated tool name."""
    # A global "do not use any tools" beats an explicit name in the same
    # message: the user is allowed to change their mind after naming a tool.
    if tools_disallowed(text):
        return False
    for match in re.finditer(pattern, text or "", re.I):
        before = text[max(0, match.start() - 80):match.start()]
        after = text[match.end():match.end() + 80]
        # Negation must be in the same clause. "Do not use VibeCoder" must not
        # silently negate an unrelated "filesystem.list" several lines away.
        if _NEARBY_NEGATION.search(before):
            continue
        if re.match(r"[^.?!\n]*\b(?:do\s+not|don't|never|not|no)\b", after, re.I):
            continue
        return True
    return False


def _vision_plan(text: str, rationale: str) -> Plan:
    """One direct-result frame analysis, never a continuing vision loop."""
    prompt = re.sub(
        r"\bvision\s*\.\s*analyze\b", "", text.strip(), flags=re.I
    ).strip(" ,;:-")
    if not prompt:
        prompt = "Describe exactly what you see in the camera frame."
    # Keep the VLM prompt bounded. A vague, open-ended request is sent as-is;
    # the model's observation is returned unchanged by the direct-result path.
    prompt = f"Using the image, answer this request concisely: {prompt[:400]}"
    return Plan(
        goal=f"Analyze one camera frame: {text[:80]}",
        steps=[
            Step(
                "vision.analyze",
                "Analyze one camera frame",
                {"prompt": prompt},
                RiskLevel.LOW_RISK,
            )
        ],
        category=ModelCategory.VISION,
        intent="vision",
        complexity=1,
        needs_memory=False,
        rationale=rationale,
        direct_result=True,
    )


def _explicit_tool_plan(text: str) -> Plan | None:
    """Plan a request that names one of Alan's registered tools itself.

    Only explicit names qualify. Ordinary prose still goes through the existing
    intent rules, so this is an additive path rather than a new classifier.
    """
    # An affirmative coding-agent request outranks a mention of a read-only
    # tool: "use filesystem.list, then Vibecoder to fix math.js" is delegation.
    if _VIBECODER.search(text) and not _VIBECODER_NEGATION.search(text):
        return None

    if _tool_named(text, _EXPLICIT_TOOL_PATTERNS["filesystem.list"]):
        path = _fs_path(text)
        if path is not None:
            return Plan(
                goal=f"List files in {path}",
                steps=[Step("fs_list", f"List files in {path}", {"path": path})],
                category=ModelCategory.FAST,
                intent="filesystem",
                complexity=1,
                needs_memory=False,
                rationale="request explicitly names filesystem.list and a path",
                direct_result=True,
            )

    if _tool_named(text, _EXPLICIT_TOOL_PATTERNS["filesystem.read"]):
        path = _fs_path(text, allow_filename=True)
        if path is not None:
            return Plan(
                goal=f"Read {path}",
                steps=[Step("fs_read", f"Read {path}", {"path": path})],
                category=ModelCategory.GENERAL,
                intent="filesystem",
                complexity=1,
                needs_memory=False,
                rationale="request explicitly names filesystem.read and a path",
                direct_result=True,
            )

    if _tool_named(text, _EXPLICIT_TOOL_PATTERNS["memory.search"]):
        return Plan(
            goal="Search memory",
            steps=[Step("memory.search", "Search memory",
                        {"query": text.strip()})],
            category=ModelCategory.FAST,
            intent="memory",
            complexity=1,
            needs_memory=False,
            rationale="request explicitly names memory.search",
            direct_result=True,
        )

    if _tool_named(text, _EXPLICIT_TOOL_PATTERNS["memory.remember"]):
        return Plan(
            goal="Remember this fact",
            steps=[Step("memory.remember", "Remember this fact",
                        {"content": text.strip()})],
            category=ModelCategory.FAST,
            intent="memory",
            complexity=1,
            needs_memory=False,
            rationale="request explicitly names memory.remember",
            direct_result=True,
        )

    if _tool_named(text, _EXPLICIT_TOOL_PATTERNS["web.open"]):
        url = _url_in_text(text)
        if url is not None:
            return Plan(
                goal=f"Open {url}",
                steps=[Step("web_open", f"Open {url}", {"url": url})],
                category=ModelCategory.FAST,
                intent="web_open",
                complexity=1,
                needs_memory=False,
                rationale="request explicitly names web.open and a URL",
                direct_result=True,
            )

    if _tool_named(text, _EXPLICIT_TOOL_PATTERNS["system.info"]):
        return Plan(
            goal="Report system information",
            steps=[Step("system_info", "Report system information", {})],
            category=ModelCategory.FAST,
            intent="system_info",
            complexity=1,
            needs_memory=False,
            rationale="request explicitly names system.info",
            direct_result=True,
        )

    if _tool_named(text, _EXPLICIT_TOOL_PATTERNS["vision.analyze"]):
        return _vision_plan(text, "request explicitly names vision.analyze")

    return None


def _open_target(text: str) -> tuple[str | None, str]:
    """Split "open youtube and tell me about it" into ("youtube", "tell me about it").

    Returns ``(None, "")`` when the verb is present but nothing usable follows.
    """
    match = _OPEN_VERB.match(text)
    if not match:
        return None, ""

    words = match.group("target").replace("?", " ").replace("!", " ").split()
    # Whether the request opened with an article has to be recorded *before* the
    # filler loop below discards it, otherwise "run the tests" is judged as the
    # bare noun "tests" and reads like a program name.
    led_with_determiner = bool(
        words and words[0].strip("\"'.,:").lower() in _OPEN_DETERMINERS
    )
    target_words: list[str] = []
    remainder_words: list[str] = []
    for index, word in enumerate(words):
        bare = word.strip("\"'.,:").lower()
        if not bare:
            continue
        if bare in _OPEN_STOP:
            remainder_words = words[index:]
            break
        target_words.append(word.strip("\"'.,:"))

    while target_words and target_words[-1].strip("\"'.,:").lower() in _OPEN_FILLER:
        target_words.pop()
    while target_words and target_words[0].strip("\"'.,:").lower() in _OPEN_FILLER:
        target_words.pop(0)

    target = " ".join(target_words).strip()
    if not target:
        return None, ""
    # A questioned request needs no extra test. The determiner rule below is
    # already the right guard for them, because that is exactly where a question
    # about ability lives: "can you open a socket", "could you open a file
    # descriptor". Demanding a *confirmed installed program* as well was tried and
    # rejected -- it broke "would you open youtube", which is not a program, even
    # though the user plainly wants a website opened. Requiring the OS to confirm
    # an app is the correct bar for a determiner, where spelling cannot decide, and
    # the wrong bar for a bare name.
    if led_with_determiner and not _is_launchable(target):
        return None, ""
    return target, " ".join(remainder_words).strip()


#: Politeness and request wrappers that may precede a scheduling verb, the
#: same family as _OPEN_POLITE: forms that can only begin a sentence *about*
#: asking, never a sentence that happens to mention scheduling.
_SCHEDULE_PREFIX = re.compile(
    r"^\s*(?:please\s+|"
    r"(?:can|could|would|will)\s+you\s+(?:please\s+)?|"
    r"(?:i\s+(?:need|want)\s+you\s+to|i'?d\s+like\s+you\s+to)\s+)?",
    re.I,
)
#: The scheduling verbs themselves, removed from the payload after the timing
#: phrase is gone so "schedule a daily check of the news at 07:30" leaves
#: "a daily check of the news" rather than leaking the schedule words into the
#: task that will be executed every day.
_SCHEDULE_VERBS = re.compile(
    r"\b(?:schedule|reschedule|unschedule|set\s+(?:up\s+)?(?:a\s+)?"
    r"(?:reminder|alarm)(?:\s+for|\s+to)?|make\s+(?:an?\s+)?"
    r"(?:reminder|alarm)(?:\s+for)?)\b",
    re.I,
)


def _schedule_parts(text: str) -> tuple[str, str]:
    """Split a schedule request into ``(task payload, when phrase)``.

    Three shapes exist and each has its own reading:

    ``remind me ... to X``     the payload is what follows "to"
    ``schedule X <when>``      the payload is the request with the timing
                               phrase and the scheduling verbs removed
    ``<when> X`` (cancel etc.) the payload is what remains

    *Every* timing fragment the sentence contains is removed from the payload
    and joined into the when phrase: "schedule a backup at 07:30 daily" has two
    fragments, and dropping either would leave the clock inside the task that
    runs every day -- or, worse, lose the daily recurrence because only the
    time survived the extraction. ``parse_when`` accepts the join in any word
    order, so the join order does not matter.
    """
    matches = list(_WHEN.finditer(text))
    when = " ".join(m.group(0).strip() for m in matches)

    payload = text
    to_match = re.search(r"\bremind\s+(?:me|you)\b[^!?]*?\bto\b\s*(.+)", text, re.I)
    if to_match:
        payload = to_match.group(1)
    for fragment in matches:
        payload = payload.replace(fragment.group(0), " ")
    payload = _SCHEDULE_PREFIX.sub("", payload)
    payload = _SCHEDULE_VERBS.sub(" ", payload)
    payload = re.sub(r"\s{2,}", " ", payload).strip(" ,.-")
    if not payload:
        payload = text.strip()
    return payload, when


def _skill_plan(text: str, entry: Skill, *, explicit: bool) -> Plan:
    """Load one ECC entry, then answer with its instructions in context.

    The only shape skill use can take in Alan: the model layer has no
    function-calling, so an entry's text arrives the way recalled memory does
    -- as an observation the answer step reads. Load first, answer second, and
    the original request travels with the answer step so the match never drops
    part of what the user asked.
    """
    return Plan(
        goal=f"Apply ECC {entry.kind} '{entry.name}'",
        steps=[
            Step("load_skill", f"Load ECC {entry.kind} {entry.name}",
                 {"kind": entry.kind, "name": entry.name}, RiskLevel.SAFE),
            Step("answer", "Answer following the loaded instructions",
                 {"query": text}, RiskLevel.SAFE),
        ],
        category=ModelCategory.GENERAL,
        intent="use_skill",
        complexity=2,
        rationale=(
            f"request explicitly names the ECC {entry.kind} '{entry.name}'"
            if explicit
            else f"request wording overlaps the ECC {entry.kind} '{entry.name}'"
        ),
    )


# -- second brain -----------------------------------------------------
#: A query aimed at the user's *own* corpus rather than the web. The noun is
#: deliberately possessive ("my notes", "my docs", "second brain") because
#: "search the web for the release notes" is a web search, and matching a bare
#: "notes" would hijack it.
_KNOWLEDGE_NOUN = re.compile(
    r"\b(?:my\s+notes?|our\s+notes?|my\s+brain|(?:the\s+)?second\s+brain|"
    r"knowledge\s*base|my\s+knowledge|my\s+(?:docs?|documents?|corpus)|corpus)\b",
    re.I,
)
_KNOWLEDGE_VERB = re.compile(
    r"\b(?:search|find|look\s*up|tell\s+me|remind\s+me|ask|show|query|"
    r"what\s+do\s+i\s+know|dig)\b",
    re.I,
)
_KNOWLEDGE_WHAT = re.compile(r"\bwhat\s+do\s+i\s+know\b", re.I)
_KNOWLEDGE_INGEST = re.compile(
    r"\b(?:ingest|re-?index|reindex|embed)\b|(?:^|\bplease\s+)index\b", re.I
)
_KNOWLEDGE_PATH = re.compile(
    r"""(?P<path>(?:[A-Za-z]:[\\/]|\.{1,2}[\\/]|[\\/])[^\s"']+|[^\s"']+[\\/][^\s"']+)"""
)


def _knowledge_query(text: str) -> str:
    """Strip the "search my notes for" scaffolding, leaving the topic.

    The store tokenises, so a little scaffolding left in would only dilute the
    ranking; removing it makes "what do I know about pricing" search for
    ``pricing`` rather than for the entire question.
    """
    patterns = (
        r"^\s*(?:please\s+)?(?:search|find|look\s*up|show\s+me|tell\s+me|ask|query)\s+"
        r"(?:in\s+)?(?:my|our|the)?\s*"
        r"(?:notes?|brain|second\s+brain|knowledge\s*base|knowledge|docs?|documents?|corpus)\s*"
        r"(?:for|about|:)?\s*",
        r"^\s*what\s+do\s+i\s+know\s+about\s+",
    )
    for pattern in patterns:
        stripped = re.sub(pattern, "", text, flags=re.I)
        if stripped != text and stripped.strip():
            return stripped.strip()
    return text.strip()


class HeuristicPlanner(Planner):
    """Deterministic intent classification. No model required."""

    name = "heuristic"

    def __init__(self, skills: EccCatalog | None = None) -> None:
        #: The ECC library when the integration is on; ``None`` (the default)
        #: disables both skill matches and leaves every other intent exactly
        #: as it was.
        self.skills = skills

    def plan(
        self,
        request: str,
        *,
        context: str = "",
        allowed_tools: frozenset[str] | None = None,
    ) -> Plan:
        text = (request or "").strip()
        steps: list[Step] = []

        # A namespaced tool name is an explicit execution instruction. It must
        # be recognised before prose rules can degrade it to ``chat``/``answer``
        # and leave the model to emit tool-call syntax as if it were the result.
        explicit = _explicit_tool_plan(text)
        if explicit is not None:
            return explicit

        # Explicit on-demand seeing. Deliberately checked before schedule /
        # research rules so "what do you see?" cannot degrade to chat, while
        # "see the schedule" and "look up the docs" fail the narrow pattern.
        if _tool_named(text, _VISION_REQUEST_PATTERN):
            return _vision_plan(text, "request explicitly asks Alan to see")

        # Schedule intent first: "remember to ..." is an instruction to do
        # something later (handled below), not a fact to store, and "check the
        # news every morning" is one recurring task rather than one search.
        if _SCHEDULE_CANCEL.search(text):
            return Plan(
                goal=f"Cancel scheduled work: {text[:80]}",
                steps=[Step("schedule_remove", "Stop matching scheduled tasks",
                            {"match": text}, RiskLevel.LOW_RISK)],
                category=ModelCategory.FAST,
                intent="schedule_remove",
                complexity=1,
                needs_memory=False,
                rationale="request cancels a reminder or scheduled task",
            )
        if _SCHEDULE.search(text):
            if _SCHEDULE_LIST.search(text):
                return Plan(
                    goal="Show scheduled tasks",
                    steps=[Step("schedule_list", "List the schedule", {},
                                RiskLevel.SAFE)],
                    category=ModelCategory.FAST,
                    intent="schedule_list",
                    complexity=1,
                    needs_memory=False,
                    rationale="request asks to see the current schedule",
                )
            payload, when = _schedule_parts(text)
            steps = [
                Step("schedule_add", f"Schedule: {payload[:60]}",
                     {"task": payload, "when": when}, RiskLevel.LOW_RISK),
            ]
            return Plan(
                goal=f"Schedule: {payload[:80]}",
                steps=steps,
                category=ModelCategory.FAST,
                intent="schedule",
                complexity=1,
                needs_memory=False,
                rationale="request names a recurrence or clock time",
            )

        # Second-brain intent. Checked before the memory and web-research
        # intents: "search my notes for the pricing decision" must reach the
        # local store rather than becoming a web search, and "index D:/notes"
        # must not become a lookup. Web research keeps precedence for anything
        # without a possessive corpus noun, so "search the web for the release
        # notes" is untouched.
        if _KNOWLEDGE_INGEST.search(text) and _KNOWLEDGE_PATH.search(text):
            paths = [match.group("path") for match in _KNOWLEDGE_PATH.finditer(text)]
            return Plan(
                goal=f"Index into the second brain: {text[:80]}",
                steps=[
                    Step(
                        "kb_ingest",
                        f"Index {len(paths)} path(s)",
                        {
                            "paths": paths,
                            "reindex": bool(re.search(r"re-?index", text, re.I)),
                        },
                        RiskLevel.LOW_RISK,
                    )
                ],
                category=ModelCategory.FAST,
                intent="knowledge_ingest",
                complexity=1,
                needs_memory=False,
                rationale="request names paths and an ingest verb",
            )
        if _KNOWLEDGE_WHAT.search(text) or (
            _KNOWLEDGE_NOUN.search(text) and _KNOWLEDGE_VERB.search(text)
        ):
            query = _knowledge_query(text)
            return Plan(
                goal=f"Search the second brain: {query[:80]}",
                steps=[
                    Step(
                        "kb_search",
                        f"Search the second brain for: {query[:60]}",
                        {"query": query, "top_k": 8},
                        RiskLevel.SAFE,
                    )
                ],
                category=ModelCategory.GENERAL,
                intent="knowledge_search",
                complexity=2,
                rationale="request asks about the user's own corpus",
            )

        # Personal music concierge. Playback opens only a fixed music-service
        # search URL and is gated by its own explicit capability.
        if _MUSIC_TASTE.search(text):
            cancel = bool(re.search(r"\b(cancel|stop)\b", text, re.I))
            return _music_plan(
                "music_taste",
                "Cancel the guided music taste test" if cancel else "Start the guided music taste test",
                {"action": "cancel" if cancel else "start"},
                "music_taste",
            )
        if _MUSIC_RATE.search(text):
            negative = bool(re.search(r"\b(hate|dislike)\b", text, re.I))
            item = "this song" if re.search(r"\bthis (?:song|track)\b", text, re.I) else text
            return _music_plan("music_rate", "Save music feedback",
                               {"item": item, "rating": 1 if negative else 5}, "music_rate")
        if _MUSIC_EXPORT.search(text) and not re.search(
            r"\b(?:youtube|youtube music)\b", text, re.I
        ):
            return _music_plan(
                "music_export", "Export the local listening history playlist",
                {}, "music_export",
            )
        if _MUSIC_PUBLISH.search(text):
            return _music_plan(
                "music_publish", "Create a private YouTube playlist from listening history",
                {}, "music_publish", risk=RiskLevel.MEDIUM_RISK,
            )
        if _MUSIC_EXPORT.search(text):
            return _music_plan(
                "music_export", "Export the local listening history playlist",
                {}, "music_export",
            )
        if _MUSIC_HISTORY.search(text):
            return _music_plan(
                "music_history", "Show recently played tracks",
                {}, "music_history",
            )
        if _MUSIC_STATUS.search(text):
            return _music_plan("music_status", "Show music taste profile", {}, "music_status")
        if _MUSIC_STOP.search(text):
            return _music_plan("music_stop", "Stop the current music session",
                               {}, "music_stop", risk=RiskLevel.SAFE)
        if _MUSIC_NEXT.search(text):
            return _music_plan("music_next", "Skip to the next track",
                               {}, "music_next", risk=RiskLevel.SAFE)
        if _MUSIC_DISCOVER.search(text) and not _MUSIC_NEGATION.search(text):
            return _music_plan("music_discover", "Find matching new releases",
                               {"query": _music_query(text)}, "music_discover")
        if _MUSIC_PLAY.search(text) and not _MUSIC_NEGATION.search(text):
            query = _music_query(text) or "music"
            return _music_plan("music_play", "Play matching music",
                               {"query": query}, "music_play",
                               risk=RiskLevel.SAFE)

        # Memory intent: an explicit store/forget is the whole task.
        # Checked before coding and research so "save to memory" / "search memory"
        # requests are not hijacked by "test" -> coding or "search" -> web search.
        is_memory_write = bool(
            # "remember that X" / "note that X" are explicit store commands.
            # Bare "remember" is excluded when it is part of the question
            # "do you remember X?" -- that is a recall, not a write.
            re.search(r"\b(remember|note that)\b", text, re.I)
            and not re.search(r"\bdo you remember\b", text, re.I)
            or _MEMORY_WRITE.search(text)
        )
        is_memory_search = bool(
            _MEMORY_SEARCH.search(text)
            or re.search(r"\b(what do you know|do you remember)\b", text, re.I)
            or _MEMORY_RECALL.search(text)
        )
        if is_memory_write or is_memory_search or _MEMORY.search(text):
            intent = "memory"
            steps: list[Step] = []
            if is_memory_search and not is_memory_write:
                # Pure recall: only search, don't store.
                steps.append(
                    Step(
                        "memory.search",
                        "Search memory for the requested fact",
                        {"query": text},
                        RiskLevel.SAFE,
                    )
                )
            else:
                # Write (or write+search): check what's known, then store.
                # When updating a preference, first search for any existing
                # preference about the same topic so the old one can be
                # forgotten. The memory.search step above finds old matches;
                # we add a forget step for each old preference found.
                steps.append(
                    Step(
                        "memory.search",
                        "Check what is already known",
                        {"query": text},
                        RiskLevel.SAFE,
                    )
                )
                steps.append(
                    Step(
                        "memory.remember",
                        "Store the new fact",
                        {"text": text},
                        RiskLevel.LOW_RISK,
                    )
                )
            return Plan(
                goal=f"Update memory: {text[:80]}",
                steps=steps,
                category=ModelCategory.FAST,
                intent=intent,
                complexity=1,
                rationale="request contains an explicit memory verb",
            )

        if re.search(r"\bforget\b|\bdelete (my |the )?memor", text, re.I):
            return Plan(
                goal=f"Forget stored memory: {text[:80]}",
                steps=[Step("forget", "Erase matching memory", {"text": text},
                            RiskLevel.HIGH_RISK)],
                category=ModelCategory.FAST,
                intent="memory",
                complexity=1,
                rationale="request asks to erase memory",
                needs_memory=False,
            )

        # Explicit skill invocation, checked before the generic intents so a
        # request that *names* an ECC entry gets that entry's instructions --
        # "use the security-review skill" must not degrade into a generic
        # coding or chat plan. Memory and schedule keep precedence above:
        # "remember to follow the TDD skill" is still a memory write.
        if self.skills is not None:
            named = self.skills.match_explicit(text)
            if named is not None:
                return _skill_plan(text, named, explicit=True)

        # VibeCoder intent: check before open_target so "run VibeCoder on this
        # code" delegates to Vibecoder rather than being parsed as "open VibeCoder".
        # But if the request starts with an open verb targeting something else
        # ("open cmd and then start vibecoder"), let open_target handle it.
        _open_match = _OPEN_VERB.match(text)
        _open_targets_other = bool(
            _open_match and
            _open_match.group("target").strip() and
            _open_match.group("target").strip().split()[0].strip("\"'.,:").lower()
            != "vibecoder"
        )
        if (
            _VIBECODER.search(text)
            and not _VIBECODER_NEGATION.search(text)
            and not _open_targets_other
        ):
            wants_change = bool(_CODING_CHANGE.search(text))
            delegate_action = ("vibecoder_delegate" if wants_change
                               else "vibecoder_inspect")
            steps = [
                Step("memory.search", "Load relevant project memory", {"query": text},
                     RiskLevel.SAFE),
                Step(
                    delegate_action,
                    ("Let VibeCoder make the change and run the tests"
                     if wants_change
                     else "Let VibeCoder inspect the code, read-only"),
                    {"task": text, "cwd": "", "read_only": not wants_change},
                    RiskLevel.MEDIUM_RISK if wants_change else RiskLevel.LOW_RISK,
                ),
                Step("vibecoder_report", "Report what is verified and what is not",
                     {}, RiskLevel.SAFE),
            ]
            complexity = 4 if len(text.split()) > 25 else 3
            return Plan(
                goal=(f"Modify code: {text[:80]}" if wants_change
                      else f"Inspect code: {text[:80]}"),
                steps=steps,
                category=ModelCategory.CODING,
                intent="vibecoder_delegate" if wants_change else "vibecoder_inspect",
                complexity=complexity,
                rationale=(
                    "request asks for a code change, so it is delegated to Vibecoder "
                    "and reported, not written by Alan"
                    if wants_change
                    else "request is about code but asks for no change; read-only "
                         "delegation"
                ),
            )

        target, remainder = _open_target(text)
        # A URL target is read for its content via web.open, not launched via
        # system.open (which only opens the browser and extracts nothing) and
        # not treated as a source file (which would route to Vibecoder). Check
        # URLs first so .html URLs are not mistaken for source files.
        if target and looks_like_url(target):
            steps = [
                Step("web_open", f"Read {target}", {"url": target},
                     RiskLevel.MEDIUM_RISK),
            ]
            if remainder:
                second, third = _open_target(_strip_connective(remainder))
                if second:
                    steps.append(
                        Step("open_target", f"Open {second}",
                             {"target": second}, RiskLevel.MEDIUM_RISK)
                    )
                    if third:
                        steps.append(
                            Step("answer", f"Also answer: {third}",
                                 {"query": third}, RiskLevel.SAFE)
                        )
                else:
                    steps.append(
                        Step("answer", f"Also answer: {remainder}",
                             {"query": remainder}, RiskLevel.SAFE)
                    )
            return Plan(
                goal=f"Read {target}",
                steps=steps,
                category=ModelCategory.FAST,
                intent="web_open",
                complexity=1 + len(steps) - 1,
                rationale="target is a URL, so it is read via web.open "
                          "rather than launched",
            )
        if target and _looks_like_source(target) and _fs_abs(target):
            # "open D:/work/notes.txt" names a real file on this machine, so it
            # is read where it lies rather than handed to the Vibecoder reader.
            return _fs_plan(
                "fs_read", f"Read {target}", {"path": target},
                risk=RiskLevel.SAFE, category=ModelCategory.GENERAL,
                needs_memory=True,
                rationale="target is an absolute path to an existing-style "
                          "source file, so it is read directly",
            )
        if target and _looks_like_source(target):
            # "open src/core/planner.py" is a request to read a file. Launching it
            # would fail, and answering about it from memory would be a guess.
            return Plan(
                goal=f"Read {target}",
                steps=[
                    Step("vibecoder_inspect", f"Read {target} and explain it",
                         {"task": f"Read {target} and explain what it does. "
                                  f"Report what the file actually contains.",
                          "cwd": "", "read_only": True}, RiskLevel.LOW_RISK),
                    Step("vibecoder_report", "Report what was found", {},
                         RiskLevel.SAFE),
                ],
                category=ModelCategory.CODING,
                intent="vibecoder_inspect",
                complexity=2,
                rationale="target is a source file, so it is read and explained "
                          "rather than launched",
            )
        if target:
            steps = [
                Step("open_target", f"Open {target}", {"target": target},
                     RiskLevel.MEDIUM_RISK),
            ]
            # "open youtube and tell me what it is" is two requests. Dropping the
            # second because the first was recognised would quietly lose it.
            if remainder:
                # "open cmd and then start vibecoder" is also two requests, and
                # the second one is not an answer to be written -- it is another
                # thing to open. Routing it to `answer` silently downgraded
                # "start vibecoder" into a paragraph about Vibecoder. Re-run the
                # remainder through the same splitter before falling back to a
                # reply, so the capability is used instead of discarded.
                # Only one extra level: "open x, open y and tell me z" still ends
                # as a reply, which is the honest reading of three requests.
                second, third = _open_target(_strip_connective(remainder))
                if second:
                    steps.append(
                        Step("open_target", f"Open {second}",
                             {"target": second}, RiskLevel.MEDIUM_RISK)
                    )
                    if third:
                        steps.append(
                            Step("answer", f"Also answer: {third}",
                                 {"query": third}, RiskLevel.SAFE)
                        )
                else:
                    steps.append(
                        Step("answer", f"Also answer: {remainder}",
                             {"query": remainder}, RiskLevel.SAFE)
                    )
            return Plan(
                goal=f"Open {target}",
                steps=steps,
                category=ModelCategory.FAST,
                intent="open",
                complexity=1 + len(steps) - 1,
                rationale="request begins with a verb that opens something",
            )

        # A URL anywhere in the request should be read via web.open, even
        # when the verb is not in _OPEN_VERB (e.g. "read https://example.com").
        # Checked after open_target so non-URL open targets still reach it,
        # but before filesystem so URLs are never mistaken for local paths.
        _url = _url_in_text(text)
        if _url is not None:
            return Plan(
                goal=f"Read {_url}",
                steps=[Step("web_open", f"Read {_url}", {"url": _url},
                            RiskLevel.MEDIUM_RISK)],
                category=ModelCategory.FAST,
                intent="web_open",
                complexity=1,
                rationale="request names a URL, so it is read via web.open",
            )

        fs_plan = _filesystem_plan(text)
        if fs_plan is not None:
            return fs_plan

        if _CODING.search(text) or (
            _VIBECODER.search(text) and not _VIBECODER_NEGATION.search(text)
        ) or _CODE_READ.search(text):
            wants_change = bool(_CODING_CHANGE.search(text))
            # Alan does not write code. The local model is a 1.5b one, and a
            # plausible-looking edit from a model that small is worse than no
            # edit at all, because the user cannot tell the difference by
            # reading the diff. Vibecoder runs a 550B model behind a real agent
            # loop with tools, so it does the work and Alan reports on it.
            #
            # The old plan (analyze -> code -> run_tests -> review_diff) is what
            # this replaces. Its `code` step invoked Alan's own model to write a
            # file; `run_tests` and `review_diff` then let Alan's model narrate
            # work it could not actually check.
            delegate_action = ("vibecoder_delegate" if wants_change
                               else "vibecoder_inspect")
            steps = [
                Step("memory.search", "Load relevant project memory", {"query": text},
                     RiskLevel.SAFE),
                Step(
                    delegate_action,
                    ("Let Vibecoder make the change and run the tests"
                     if wants_change
                     else "Let Vibecoder inspect the code, read-only"),
                    # cwd is deliberately empty rather than ".". The directory is
                    # resolved once, by the tool, from settings -- and refusing to
                    # guess here is what stops a vague request being applied to
                    # whichever project happened to be current.
                    {"task": text, "cwd": "", "read_only": not wants_change},
                    RiskLevel.MEDIUM_RISK if wants_change else RiskLevel.LOW_RISK,
                ),
                # Always last. The report is the deliverable, and it is a
                # separate step so the honesty contract is structural: a plan
                # that delegates has no way to skip saying what was and was not
                # done.
                Step("vibecoder_report", "Report what is verified and what is not",
                     {}, RiskLevel.SAFE),
            ]
            complexity = 4 if len(text.split()) > 25 else 3
            return Plan(
                goal=(f"Modify code: {text[:80]}" if wants_change
                      else f"Inspect code: {text[:80]}"),
                steps=steps,
                category=ModelCategory.CODING,
                intent="vibecoder_delegate" if wants_change else "vibecoder_inspect",
                complexity=complexity,
                rationale=(
                    "request asks for a code change, so it is delegated to Vibecoder "
                    "and reported, not written by Alan"
                    if wants_change
                    else "request is about code but asks for no change; read-only "
                         "delegation"
                ),
            )

        # OpenManus delegation: explicit naming or clearly complex external
        # research (compare/versus/sources with multiple sources). Ordinary
        # research keeps using Alan's own search_web path below.
        if not _OPENMANUS_NEGATION.search(text) and (
            _OPENMANUS.search(text)
            or bool(re.search(r"\b(compare|versus|vs\.?|at least \d+ sources|"
                              r"multiple sources|three sources|credible sources)\b", text, re.I))
        ):
            steps = [
                Step("openmanus_delegate", "Delegate to OpenManus",
                     {"task": text}, RiskLevel.LOW_RISK),
            ]
            return Plan(
                goal=f"OpenManus delegation: {text[:80]}",
                steps=steps,
                category=ModelCategory.REASONING,
                intent="openmanus_delegate",
                complexity=3,
                rationale="request names OpenManus or asks for multi-source comparison",
                direct_result=True,
            )

        if _RESEARCH.search(text):
            steps = [
                Step("memory.search", "Load relevant memory", {"query": text},
                     RiskLevel.SAFE),
                Step("search_web", "Search the web", {"query": text},
                     RiskLevel.LOW_RISK),
                Step("summarize", "Summarise with sources", {}, RiskLevel.SAFE),
            ]
            return Plan(
                goal=f"Research: {text[:80]}",
                steps=steps,
                category=ModelCategory.REASONING,
                intent="research",
                complexity=3,
                rationale="request asks for external information",
            )

        # Last chance before plain chat: multi-word ECC names whose tokens all
        # appear in the request ("what's the tdd workflow?"). Runs only where
        # coding, research, memory and schedule already declined the request,
        # so it can never hijack an intent that had work of its own; single-word
        # names never match here at all.
        if self.skills is not None:
            implied = self.skills.match_implicit(text)
            if implied is not None:
                return _skill_plan(text, implied, explicit=False)

        # Default: a conversational turn, but still consult memory.
        steps = [Step("answer", "Answer from context and memory", {"query": text},
                      RiskLevel.SAFE)]
        return Plan(
            goal=text[:120] or "Respond to the user",
            steps=steps,
            category=ModelCategory.GENERAL,
            intent="chat",
            complexity=2 if len(text.split()) > 30 else 1,
            rationale="no tool-specific intent detected",
        )


class ModelPlanner(Planner):
    """Model-assisted classification layered over the heuristic.

    Deliberately does not *replace* the heuristic: it only reclassifies the
    intent and may add a step. That keeps behaviour predictable when the model
    is wrong, which is the common case.
    """

    name = "model"

    _PROMPT = (
        "Classify the request. Answer with exactly one word: "
        "chat, memory, research, coding, or open.\n\nRequest: {request}"
    )

    def __init__(self, model: ModelProvider, fallback: Planner | None = None) -> None:
        self.model = model
        self.fallback = fallback or HeuristicPlanner()

    def plan(
        self,
        request: str,
        *,
        context: str = "",
        allowed_tools: frozenset[str] | None = None,
    ) -> Plan:
        base = self.fallback.plan(request, context=context, allowed_tools=allowed_tools)
        try:
            reply = self.model.chat(
                [{"role": "user", "content": self._PROMPT.format(request=request[:600])}]
            )
        except Exception:
            return base  # model down -> deterministic behaviour

        verdict = (reply or "").strip().lower()
        for candidate in ("memory", "research", "coding", "open", "chat"):
            if verdict.startswith(candidate):
                if candidate != base.intent:
                    # A recurrence request is not up for reclassification: the
                    # model is offered no "schedule" word in its prompt, so a
                    # mismatch here means confusion, not insight -- and
                    # relabelling schedule steps as "chat" would strip them
                    # from the tool catalog the model is shown. The same
                    # applies to use_skill: the plan's whole purpose is the
                    # load_skill step, and relabelling it would hide the
                    # skill.read tool from the catalog that step runs against.
                    # And to filesystem: the candidate list below offers no
                    # "filesystem" word, so a mismatch can only be confusion --
                    # relabelling would point the fs_read step at a tool
                    # catalog that no longer names filesystem.read.
                    if (base.intent.startswith("schedule")
                            or base.intent in ("use_skill", "filesystem")):
                        return base
                    replanned = self.fallback.plan(
                        request, context=context, allowed_tools=allowed_tools
                    )
                    replanned.intent = candidate
                    replanned.rationale = (
                        f"{base.rationale}; model classified as {candidate}"
                    )
                    replanned.direct_result = base.direct_result
                    return replanned
                return base
        return base
