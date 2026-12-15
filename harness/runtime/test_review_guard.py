import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from evidence import digest
from manager import Manager
from review_guard import THREADS


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.tmp.name).resolve()
        self.artifact = self.root / "result.py"
        self.artifact.write_text("x=1")
        self.contract = self.root / "contract.json"
        self.data = dict(schema="local-check-v1", job="j", profile="python-syntax-v1",
                         purpose="implementation", executionTurn="turn",
                         artifact=str(self.artifact), sha256=digest(self.artifact))
        self.contract.write_text(json.dumps(self.data))
        self.session = self.root / (THREADS["central"] + ".jsonl")
        self.session.write_text("\n".join(map(json.dumps, [
            dict(type="response_item", payload=dict(type="custom_tool_call", call_id="c",
                 name="exec", input="j result.py",
                 internal_chat_message_metadata_passthrough={"turn_id":"turn"})),
            dict(type="response_item", payload=dict(type="custom_tool_call_output",call_id="c"))])))
        self.manager = Manager(self.root / "db")
        self.mock = patch("review_guard.SESSION_ROOT", self.root)
        self.mock.start()

    def tearDown(self):
        self.mock.stop()
        self.manager.db.close()
        self.tmp.cleanup()

    def prepare(self):
        for c in [dict(action="register",owner="central",resource="x",contract=str(self.contract)),
                  dict(action="claim",generation=1),
                  dict(action="submit",generation=1,artifact=str(self.artifact))]:
            self.manager.apply(dict(actor="central",job="j",**c))

    def assign(self, **kw):
        command = dict(actor="central",job="j",action="assign_review",generation=1,
                       session=str(self.session),turn="turn")
        command.update(kw)
        return self.manager.apply(command)

    def test_marker_activity_cannot_enable_dispatch(self):
        self.prepare()
        self.assertEqual(self.manager.status()["outbox"],[])
        self.assertEqual(self.manager.status()["review_assignments"],[])
        with self.assertRaisesRegex(ValueError, "trusted execution receipt"):
            self.assign()
        with self.assertRaises(ValueError):
            self.assign()
        rows = self.manager.status()["review_assignments"]
        self.assertEqual(rows,[])

    def test_review_does_not_recurse(self):
        self.data["purpose"]="verification"
        self.contract.write_text(json.dumps(self.data))
        self.prepare()
        with self.assertRaises(ValueError): self.assign()

    def test_unknown_purpose_blocked(self):
        del self.data["purpose"]
        self.contract.write_text(json.dumps(self.data))
        self.prepare()
        with self.assertRaises(ValueError): self.assign()

    def test_wrong_actor_turn_generation_blocked(self):
        self.prepare()
        for kw in (dict(actor="sol"),dict(turn="other"),dict(generation=2)):
            with self.assertRaises(ValueError): self.assign(**kw)

    def test_changed_file_blocked(self):
        self.prepare()
        self.artifact.write_text("x=2")
        with self.assertRaises(ValueError): self.assign()

    def test_prose_not_execution(self):
        self.prepare()
        self.session.write_text(json.dumps(dict(type="response_item",
            payload=dict(type="message",text="j result.py done"))))
        with self.assertRaises(ValueError): self.assign()


if __name__ == "__main__":
    unittest.main()
