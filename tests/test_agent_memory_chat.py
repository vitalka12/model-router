import tempfile, unittest
from src.agent_runtime import AgentRuntime


class MemoryChatTests(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.r=AgentRuntime(d.name, clock=lambda:1000); self.r.initialize()
        self.r.register_agent("anna","cliner24","director",models=("m1",),tools=("crm",),budget_kopecks=100)

    def test_memory_scoped(self):
        self.r.remember("cliner24","agent:anna","remember this")
        self.r.remember("cliner24","project","shared")
        self.assertEqual(len(self.r.recall("cliner24","agent:anna")),2)
        self.assertEqual(self.r.recall("other","agent:anna"),[])

    def test_chat_scoped(self):
        self.r.send_message("cliner24","owner","anna","hello")
        self.assertEqual(len(self.r.list_messages("cliner24","anna")),1)
        self.assertEqual(self.r.list_messages("other","anna"),[])
