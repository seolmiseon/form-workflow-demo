from peer_test_fixtures import scoped_fixture
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from peer_loop import Loop, PEERS, REVIEWERS


def datetime_from_epoch(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00","Z")


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root=Path(self.tmp.name)
        self.loop=scoped_fixture(Loop(self.root/"db"))

    def tearDown(self):
        self.loop.db.close();self.tmp.cleanup()

    def add(self, actor="central", turn="work"):
        return self.loop.tx(lambda:self.loop.enqueue(actor,turn,[dict(callId="call",inputSha256="version")]))

    def test_all_six_edges_and_dedup(self):
        for actor in PEERS:
            ident=self.add(actor)
            self.assertEqual(self.add(actor),ident)
            rows=self.loop.db.execute("SELECT reviewer FROM reviews WHERE work=?",(ident,)).fetchall()
            self.assertEqual({r["reviewer"] for r in rows},set(REVIEWERS)-{actor})
        self.assertEqual(len(self.loop.status()["reviews"]),9)

    def test_two_reviews_required_owner_and_stale_rejected(self):
        ident=self.add()
        sol=self.loop.next("sol","review-sol")
        self.loop.next("terra","review-terra")
        evidence=dict(checked=["actual-source"],reason="independent check")
        for actor, version in [("central",sol["version"]),("sol","wrong")]:
            with self.assertRaises(ValueError):
                self.loop.verdict(actor,ident,version,"PASS",evidence)
        self.assertEqual(self.loop.verdict("sol",ident,sol["version"],"PASS",evidence),"WAITING_REVIEWS")
        self.assertEqual(self.loop.verdict("terra",ident,sol["version"],"PASS",evidence),"PEER_REVIEW_ACCEPTED")

    def test_conflict_never_releases(self):
        ident=self.add()
        s=self.loop.next("sol","s")
        self.loop.next("terra","t")
        e=dict(checked=["source"],reason="findings")
        self.loop.verdict("sol",ident,s["version"],"PASS",e)
        self.assertEqual(self.loop.verdict("terra",ident,s["version"],"REVISE",e),"REVIEW_CONFLICT")

    def test_repeated_next_in_one_turn_reuses_claim_without_duplicate_run(self):
        ident=self.add()
        first=self.loop.next("sol","one-review-turn")
        second=self.loop.next("sol","one-review-turn")
        self.assertEqual(first["id"],ident)
        self.assertEqual(second["id"],ident)
        self.assertEqual(self.loop.db.execute("SELECT COUNT(*) FROM review_runs WHERE actor=? AND requested_turn=?",
                                              ("sol","one-review-turn")).fetchone()[0],1)

    def test_maintenance_turn_with_tool_call_never_creates_work(self):
        session=self.root/"maintenance-session"
        session.write_text("")
        self.loop.scan({"terra":session})
        started=time.time()
        self.loop.mark_turn("terra","heartbeat-check","maintenance","queue polling only")
        rows=[dict(timestamp=datetime_from_epoch(started),type="event_msg",
                payload=dict(type="task_started",turn_id="heartbeat-check",started_at=started)),
              dict(timestamp=datetime_from_epoch(started+0.5),type="response_item",
                payload=dict(type="custom_tool_call",call_id="poll",name="exec",input="python peer_loop.py scan",
                    internal_chat_message_metadata_passthrough={"turn_id":"heartbeat-check"})),
              dict(timestamp=datetime_from_epoch(started+1),type="event_msg",
                payload=dict(type="task_complete",turn_id="heartbeat-check",completed_at=started+1))]
        session.write_text("\n".join(json.dumps(r) for r in rows)+"\n")
        self.loop.scan({"terra":session})
        self.assertEqual(self.loop.db.execute(
            "SELECT COUNT(*) FROM work WHERE actor='terra' AND turn='heartbeat-check'").fetchone()[0],0)
        self.assertEqual(self.loop.db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0],0)

    def test_heartbeat_message_defaults_to_maintenance_without_manual_marker(self):
        session=self.root/"heartbeat-session"
        session.write_text("")
        self.loop.scan({"terra":session})
        started=time.time()
        rows=[dict(timestamp=datetime_from_epoch(started),type="response_item",
                payload=dict(type="message",role="user",content=[dict(type="input_text",
                    text="<heartbeat><automation_id>automation-3</automation_id></heartbeat>")],
                    internal_chat_message_metadata_passthrough={"turn_id":"scheduled-poll"})),
              dict(timestamp=datetime_from_epoch(started+0.1),type="event_msg",
                payload=dict(type="task_started",turn_id="scheduled-poll",started_at=started)),
              dict(timestamp=datetime_from_epoch(started+0.5),type="response_item",
                payload=dict(type="custom_tool_call",call_id="poll",name="exec",input="queue pending",
                    internal_chat_message_metadata_passthrough={"turn_id":"scheduled-poll"})),
              dict(timestamp=datetime_from_epoch(started+1),type="event_msg",
                payload=dict(type="task_complete",turn_id="scheduled-poll",completed_at=started+1))]
        session.write_text("\n".join(json.dumps(r) for r in rows)+"\n")
        self.loop.scan({"terra":session})
        self.assertEqual(self.loop.db.execute(
            "SELECT purpose FROM turn_purposes WHERE actor='terra' AND turn='scheduled-poll'").fetchone()[0],
            "maintenance")
        self.assertEqual(self.loop.db.execute(
            "SELECT COUNT(*) FROM work WHERE actor='terra' AND turn='scheduled-poll'").fetchone()[0],0)

    def test_execution_turn_remains_eligible_after_maintenance_boundary(self):
        session=self.root/"execution-session"
        session.write_text("")
        self.loop.scan({"terra":session})
        started=time.time()
        self.loop.mark_turn("terra","real-change","maintenance","initial queue check")
        self.loop.mark_turn("terra","real-change","execution","saved revised artifact")
        rows=[dict(timestamp=datetime_from_epoch(started),type="event_msg",
                payload=dict(type="task_started",turn_id="real-change",started_at=started)),
              dict(timestamp=datetime_from_epoch(started+0.5),type="response_item",
                payload=dict(type="custom_tool_call",call_id="save",name="exec",input="save artifact",
                    internal_chat_message_metadata_passthrough={"turn_id":"real-change"})),
              dict(timestamp=datetime_from_epoch(started+1),type="event_msg",
                payload=dict(type="task_complete",turn_id="real-change",completed_at=started+1))]
        session.write_text("\n".join(json.dumps(r) for r in rows)+"\n")
        self.loop.scan({"terra":session})
        self.assertEqual(self.loop.db.execute(
            "SELECT COUNT(*) FROM work WHERE actor='terra' AND turn='real-change'").fetchone()[0],1)

    def test_review_turn_not_recursive(self):
        session=self.root/"review-session"
        session.write_text("")
        self.loop.scan({"sol":session})
        started=time.time()
        rows=[dict(timestamp="2026-10-20T09:00:00Z",type="event_msg",
                payload=dict(type="task_started",turn_id="actual-turn",started_at=started)),
              dict(timestamp="2026-10-20T09:00:01Z",type="response_item",
                payload=dict(type="custom_tool_call",call_id="review",name="exec",
                    input="const r = await tools.exec_command({cmd: 'python peer_loop.py next --actor sol --turn wrong-id'});",
                    internal_chat_message_metadata_passthrough={"turn_id":"actual-turn"}))]
        session.write_text("\n".join(json.dumps(r) for r in rows)+"\n")
        self.loop.scan({"sol":session})
        self.add("central","review-candidate")
        self.loop.next("sol","wrong-id")
        completed=datetime_from_epoch(started+2)
        with session.open("a") as stream:
            stream.write(json.dumps(dict(timestamp=completed,type="event_msg",
                payload=dict(type="task_complete",turn_id="actual-turn",completed_at=started+2)))+"\n")
        self.loop.scan({"sol":session})
        self.assertIsNone(self.add("sol","actual-turn"))
        self.assertIsNotNone(self.loop.db.execute(
            "SELECT 1 FROM review_turns WHERE actor='sol' AND turn='actual-turn'").fetchone())
        self.assertIsNone(self.loop.db.execute(
            "SELECT 1 FROM review_turns WHERE actor='sol' AND turn='wrong-id'").fetchone())

    def test_observed_review_turn_overrides_incorrect_supplied_turn(self):
        session=self.root/"review-session"
        session.write_text("")
        self.loop.scan({"terra":session})
        ident=self.add("central","candidate")
        started=time.time()
        rows=[dict(timestamp="2026-10-20T09:00:00Z",type="event_msg",
                payload=dict(type="task_started",turn_id="actual-turn",started_at=started)),
              dict(timestamp="2026-10-20T09:00:01Z",type="response_item",
                payload=dict(type="custom_tool_call",call_id="review",name="exec",
                    input="const r = await tools.exec_command({cmd: 'python peer_loop.py next --actor terra --turn wrong-id'});",
                    internal_chat_message_metadata_passthrough={"turn_id":"actual-turn"}))]
        session.write_text("\n".join(json.dumps(r) for r in rows)+"\n")
        self.loop.scan({"terra":session})
        self.assertEqual(self.loop.next("terra","wrong-id")["id"],ident)
        with session.open("a") as stream:
            stream.write(json.dumps(dict(timestamp=datetime_from_epoch(started+2),type="event_msg",
                payload=dict(type="task_complete",turn_id="actual-turn",completed_at=started+2)))+"\n")
        self.loop.scan({"terra":session})
        self.assertEqual(self.loop.db.execute(
            "SELECT COUNT(*) FROM work WHERE actor='terra' AND turn='actual-turn'").fetchone()[0],0)
        self.assertIsNotNone(self.loop.db.execute(
            "SELECT 1 FROM review_turns WHERE actor='terra' AND turn='actual-turn'").fetchone())
        self.assertIsNone(self.loop.db.execute(
            "SELECT 1 FROM review_turns WHERE actor='terra' AND turn='wrong-id'").fetchone())

    def test_quoted_review_command_does_not_hide_implementation_turn(self):
        session=self.root/"implementation-session"
        session.write_text("")
        self.loop.scan({"sol":session})
        started=time.time()
        source="quoted example: python peer_loop.py next --actor sol --turn fake"
        rows=[dict(timestamp="2026-10-20T09:00:00Z",type="event_msg",
                payload=dict(type="task_started",turn_id="implementation",started_at=started)),
              dict(timestamp="2026-10-20T09:00:01Z",type="response_item",
                payload=dict(type="custom_tool_call",call_id="source-read",name="exec",input=source,
                    internal_chat_message_metadata_passthrough={"turn_id":"implementation"})),
              dict(timestamp=datetime_from_epoch(started+2),type="event_msg",
                payload=dict(type="task_complete",turn_id="implementation",completed_at=started+2))]
        session.write_text("\n".join(json.dumps(r) for r in rows)+"\n")
        self.loop.scan({"sol":session})
        self.assertEqual(self.loop.db.execute(
            "SELECT COUNT(*) FROM work WHERE actor='sol' AND turn='implementation'").fetchone()[0],1)
        self.assertIsNone(self.loop.db.execute(
            "SELECT 1 FROM review_turns WHERE actor='sol' AND turn='implementation'").fetchone())

    def test_neighboring_review_run_does_not_hide_implementation_turn(self):
        session=self.root/"neighbor-session"
        session.write_text("")
        self.loop.scan({"sol":session})
        started=time.time()
        self.loop.db.execute("""INSERT INTO review_runs(actor,requested_turn,work,created)
          VALUES(?,?,?,?)""", ("sol","previous-review",None,started-0.25))
        rows=[dict(timestamp=datetime_from_epoch(started),type="event_msg",
                payload=dict(type="task_started",turn_id="implementation",started_at=started)),
              dict(timestamp=datetime_from_epoch(started+0.5),type="response_item",
                payload=dict(type="custom_tool_call",call_id="implementation-call",name="exec",
                    input="python -m unittest",internal_chat_message_metadata_passthrough={"turn_id":"implementation"})),
              dict(timestamp=datetime_from_epoch(started+1),type="event_msg",
                payload=dict(type="task_complete",turn_id="implementation",completed_at=started+1))]
        session.write_text("\n".join(json.dumps(r) for r in rows)+"\n")
        self.loop.scan({"sol":session})
        self.assertEqual(self.loop.db.execute(
            "SELECT COUNT(*) FROM work WHERE actor='sol' AND turn='implementation'").fetchone()[0],1)
        self.assertIsNone(self.loop.db.execute(
            "SELECT 1 FROM review_turns WHERE actor='sol' AND turn='implementation'").fetchone())

    def test_cursor_detects_new_turn_without_replaying_history(self):
        session=self.root/"session"
        session.write_text("historical data\n")
        self.loop.scan({"central":session})
        rows=[
            dict(type="response_item",payload=dict(type="custom_tool_call",call_id="c",name="exec",
                input="actual command",internal_chat_message_metadata_passthrough={"turn_id":"new"})),
            dict(type="event_msg",payload=dict(type="task_complete",turn_id="new"))]
        with session.open("a") as f:
            for row in rows: f.write(json.dumps(row)+"\n")
        self.loop.scan({"central":session})
        self.loop.scan({"central":session})
        self.assertEqual(len(self.loop.status()["work"]),1)
        self.assertEqual(len(self.loop.status()["reviews"]),2)

    def test_oversized_compaction_record_does_not_block_completed_turn(self):
        session=self.root/"oversized-session"
        session.write_text("")
        self.loop.scan({"sol":session})
        rows=[
            dict(type="compacted",payload={"message":"x"*(4*1024*1024)}),
            dict(type="response_item",payload=dict(type="custom_tool_call",call_id="c",name="exec",
                input="actual command",internal_chat_message_metadata_passthrough={"turn_id":"after-compaction"})),
            dict(type="event_msg",payload=dict(type="task_complete",turn_id="after-compaction"))]
        with session.open("w") as f:
            for row in rows: f.write(json.dumps(row)+"\n")
        first=self.loop.scan({"sol":session})
        self.assertGreater(first["sol"],4*1024*1024)
        self.assertEqual(self.loop.db.execute("SELECT COUNT(*) FROM work").fetchone()[0],0)
        self.loop.scan({"sol":session})
        self.assertEqual(self.loop.db.execute(
            "SELECT COUNT(*) FROM work WHERE actor='sol' AND turn='after-compaction'").fetchone()[0],1)

    def test_incomplete_large_record_waits_for_newline(self):
        session=self.root/"incomplete-session"
        session.write_text("")
        self.loop.scan({"sol":session})
        with session.open("w") as f: f.write('{' + 'x'*(4*1024*1024))
        self.assertEqual(self.loop.scan({"sol":session})["sol"],0)
        self.assertEqual(self.loop.db.execute("SELECT offset FROM cursors WHERE actor='sol'").fetchone()[0],0)

    def test_stale_cursor_rebaselines_instead_of_replaying_gap(self):
        session=self.root/"stale-session"
        session.write_text("old history\n")
        self.loop.scan({"central":session})
        self.loop.db.execute("UPDATE cursors SET updated=? WHERE actor='central'",(time.time()-61,))
        rows=[
            dict(type="response_item",payload=dict(type="custom_tool_call",call_id="old-gap",name="exec",
                input="historical command",internal_chat_message_metadata_passthrough={"turn_id":"old-gap"})),
            dict(type="event_msg",payload=dict(type="task_complete",turn_id="old-gap"))]
        with session.open("a") as f:
            for row in rows: f.write(json.dumps(row)+"\n")
        self.assertEqual(self.loop.scan({"central":session}),{"central":"REBASELINED"})
        self.assertEqual(len(self.loop.status()["work"]),0)


if __name__=="__main__":unittest.main()
