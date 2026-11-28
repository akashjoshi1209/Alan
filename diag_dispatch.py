import sys, tempfile
from pathlib import Path
sys.path.insert(0, 'src')

from alan.config import Settings
from alan.core.events import EventBus
from alan.core.orchestrator import Orchestrator, OrchestratorConfig
from alan.interfaces.model import ModelProvider
from alan.interfaces.types import RiskLevel
from alan.models.router import ModelRouter
from alan.permissions.gate import default_gate
from alan.tools.execution import LocalExecution
from alan.tools.registry import ToolRegistry
from alan.tools.standard import StandardTools

RAW = ('{"tool": "filesystem.list", '
       '"path": "C:\\\\work\\\\Alan\\\\__ALAN_TEST_DIRECTORY_DOES_NOT_EXIST_920"}')

class EchoModel(ModelProvider):
    def __init__(self, reply=RAW):
        self.name = "stub"; self.model = "stub:0"; self.reply = reply
        self.prompts = []
    @property
    def local(self): return True
    def chat(self, messages, system=None):
        self.prompts.append((system or "", messages[0]["content"]))
        return self.reply

def orch(registry, memory=None, model=None):
    r = ModelRouter(); r.add(model or EchoModel())
    return Orchestrator(r, registry, memory=memory, bus=EventBus(),
                        config=OrchestratorConfig(auto_remember=False))

root = Path(tempfile.mkdtemp())
ex = LocalExecution(root=root)

def std_registry():
    reg = ToolRegistry(default_gate(RiskLevel.MEDIUM_RISK), bus=EventBus())
    reg.register_provider(StandardTools(Settings(), execution=ex))
    return reg

# 1. system.info
o = orch(std_registry())
res = o.run("Use ONLY system.info. Report system info as the actual result.")
print("system.info -> success=%r output=%r" % (res.success, res.output[:200]))

# 2. filesystem.list existing dir
d = root / "existing"; d.mkdir(exist_ok=True)
(d / "alpha.txt").write_text("alpha", encoding="utf-8")
o = orch(std_registry())
req = ("Use ONLY filesystem.list.\n\nList this directory:\n%s\n\n"
       "Return the actual result.\n\nDo not create it.\n" % d)
res = o.run(req)
print("fs.list -> success=%r output=%r" % (res.success, res.output[:200]))

# 3. filesystem.list missing dir
o = orch(std_registry())
res = o.run("Use ONLY filesystem.list. List C:\\definitely\\missing and return the result.")
print("fs.list missing -> success=%r output=%r" % (res.success, res.output[:250]))

# 4. allowed_tools blocks fs_list
o = orch(std_registry())
res = o.run(req, allowed_tools=frozenset({"web.open"}))
print("blocked -> success=%r output=%r" % (res.success, res.output[:250]))
print("  plan steps:", [s["action"] for s in res.artifacts["plan"]["steps"]])

# 5. memory.search
from alan.interfaces.types import MemoryItem, MemoryLevel
from alan.memory.providers.json_store import JsonMemory
mem = JsonMemory(root / "mem")
mem.remember(MemoryItem(content="My favorite color is blue.",
                        level=MemoryLevel.L4_USER, source="test"))
o = orch(std_registry(), memory=mem)
res = o.run("Use ONLY memory.search. Search memory for my favorite color.", remember=False)
print("mem.search -> success=%r output=%r recalled=%r" % (
    res.success, res.output[:250], res.artifacts.get("recalled")))
