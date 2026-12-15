import json, tempfile, unittest, hashlib
from pathlib import Path
from unittest.mock import patch
from manager import Manager
from workflow import Workflow
from batch_continuation import Continuation
from platform_completion import verify, ROOT

class PlatformCompletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=Path(__file__).parent);self.p=Path(self.tmp.name)
        self.m=Manager(self.p/'db');self.w=Workflow(self.m)
        self.w.register({'id':'test','authorization':'user','reviewPolicy':'role-chain','finalSubmit':False,'stages':[{'id':'prepare','kind':'prepare','owner':'terra','task':'test only'}]})
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id='test:prepare'")
        self.man=self.p/'manifest.json';self.man.write_text(json.dumps({'companies':[{'company':'Example Company','platform':'saramin','postingId':'10000001'}]}),encoding='utf-8')
        self.c=Continuation(self.m);self.c.enroll('test:prepare',self.man,['Example Company'])
        self.report=self.p/'incomplete.json'
        self.report.write_text('{}')
    def tearDown(self): self.m.db.close();self.tmp.cleanup()
    def checkpoint(self): self.c.checkpoint('terra','test:prepare','Example Company','VERIFIED',[str(self.report)],'saved')
    def test_actual_incomplete_report_rejected(self):
        with self.assertRaisesRegex(ValueError,'platform completion'): self.checkpoint()
        items=json.loads(self.m.db.execute('SELECT items FROM prepare_batches').fetchone()[0])
        self.assertEqual(items['Example Company']['state'],'PENDING')
    def test_rejection_persists_one_owner_repair_request(self):
        for _ in range(2):
            with self.assertRaises(ValueError): self.checkpoint()
        leases=self.m.db.execute('SELECT * FROM recovery_leases').fetchall()
        self.assertEqual(len(leases),1)
        self.assertEqual(leases[0]['recipient'],'terra')
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],1)
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM workflow_results').fetchone()[0],0)

    def test_new_failure_not_swallowed_by_old_blocked_lease(self):
        first=self.m.incident('test:prepare','OLD_FAILURE','central','old')
        self.m.db.execute("UPDATE recovery_leases SET state='BLOCKED'")
        self.m.db.execute("UPDATE outbox SET state='BLOCKED'")
        for _ in range(2):
            with self.assertRaises(ValueError): self.checkpoint()
        lease=self.m.db.execute('SELECT * FROM recovery_leases').fetchone()
        self.assertGreater(lease['incident'],first)
        self.assertEqual(lease['state'],'PENDING')
        self.assertEqual(lease['recipient'],'terra')
        self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM outbox WHERE state='PENDING'").fetchone()[0],1)

    def test_repair_dispatch_waits_for_browser_then_queues_once(self):
        from outbox_adapter import OutboxAdapter
        from types import SimpleNamespace
        with self.assertRaises(ValueError): self.checkpoint()
        calls=[]
        def send(cmd,**kwargs):
            calls.append(cmd);return SimpleNamespace(returncode=0,stdout='queued',stderr='')
        adapter=OutboxAdapter(self.m,run=send,executable='fake-codex')
        with patch('platform_completion.environment',return_value={'ready':False,'category':'LOGIN_REQUIRED'}):
            adapter.dispatch();adapter.dispatch();self.assertEqual(calls,[])
        with patch('platform_completion.environment',return_value={'ready':True,'category':'READY'}):
            adapter.dispatch();adapter.dispatch();self.assertEqual(len(calls),1)

    def test_legacy_verified_rechecked_at_finish(self):
        with patch('batch_continuation.verify_platform_completion',return_value={'valid':True}): self.checkpoint()
        with self.assertRaisesRegex(ValueError,'platform completion'): self.w.finish('terra','test:prepare','test-turn',[str(self.report)])
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM workflow_results').fetchone()[0],0)
    def test_mock_valid_verdict_routes_through_both_boundaries(self):
        with patch('batch_continuation.verify_platform_completion',return_value={'valid':True}) as gate:
            self.checkpoint();self.w.finish('terra','test:prepare','test-turn',[str(self.report)])
            self.assertEqual(gate.call_count,2)
    def test_blocker_remains_blocker_not_verified(self):
        self.c.checkpoint('terra','test:prepare','Example Company','BLOCKED',[str(self.report)],'missing contract')
        self.w.finish('terra','test:prepare','test-turn',[str(self.report)])
    def test_unknown_platform_fails_closed(self):
        data=json.loads(self.man.read_text(encoding='utf-8'));data['companies'][0]['platform']='new-site';self.man.write_text(json.dumps(data),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'unsupported'): verify(self.man,'Example Company',[str(self.report)])
    def test_missing_binding_fails(self):
        with self.assertRaisesRegex(ValueError,'exact company'): verify(self.man,'다른회사',[str(self.report)])

if __name__=='__main__':unittest.main()
