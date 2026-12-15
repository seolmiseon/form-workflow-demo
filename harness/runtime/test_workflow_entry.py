import unittest,tempfile,time,json
from pathlib import Path
from datetime import datetime,timezone
from manager import Manager
from workflow import Workflow
from workflow_entry import begin,require_ready,validate_plan,check_restart_scope,guarded_redeliver
from unittest.mock import patch
from types import SimpleNamespace
from peer_collector import runtime_fingerprint

class EntryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(dir=Path(__file__).parent);self.db=Path(self.tmp.name)/'test.db'
        self.plan={'id':'new','authorization':'user approved','finalSubmit':False,'reviewPolicy':'role-chain','stages':[
            {'id':kind,'kind':kind,'owner':owner,'task':'authorized '+kind} for kind,owner in
            [('analysis','central'),('draft','sol'),('final-review','central'),('prepare','terra')]]}
        self.status={'database':str(self.db),'runtimeHashes':runtime_fingerprint()}
    def test_discovery_only_registers_one_actor(self):
        self.plan['scope']='discovery-only';self.plan['stages']=self.plan['stages'][:1]
        begin(self.plan,self.db,self.status,lambda _:True)
        m=Manager(self.db)
        try:
            self.assertEqual(m.db.execute('select count(*) from jobs').fetchone()[0],1)
            self.assertEqual(m.db.execute('select owner from jobs').fetchone()[0],'central')
        finally:m.db.close()
    def test_discovery_scope_cannot_expand_to_drafting(self):
        self.plan['scope']='discovery-only'
        with self.assertRaises(ValueError):validate_plan(self.plan)
    def test_source_intake_routes_only_to_search_collector(self):
        self.plan['scope']='source-intake'
        self.plan['stages']=[{'id':'collect','kind':'analysis','owner':'search','task':'collect bounded sources'}]
        begin(self.plan,self.db,self.status,lambda _:True)
        m=Manager(self.db)
        try:
            self.assertEqual(m.db.execute('select owner from jobs').fetchone()[0],'search')
            self.assertEqual(m.db.execute('select recipient from workflow_delivery').fetchone()[0],'search')
        finally:m.db.close()
    def tearDown(self):self.tmp.cleanup()
    def test_restart_rejects_old_active_plan(self):
        begin(self.plan,self.db,self.status,lambda _:True)
        with patch('workflow_entry.DEFAULT_DB',self.db):
            with self.assertRaises(RuntimeError):check_restart_scope({**self.plan,'id':'today'},self.db)
            check_restart_scope(self.plan,self.db)
    def test_invalid_authorization_rejected_before_start(self):
        with self.assertRaises(ValueError):validate_plan({**self.plan,'authorization':''})
        with self.assertRaises(ValueError):validate_plan({**self.plan,'finalSubmit':True})
    def test_dead_collector_blocks_redelivery_without_mutation(self):
        begin(self.plan,self.db,self.status,lambda _:True)
        m=Manager(self.db);w=Workflow(m)
        try:
            m.db.execute("UPDATE workflow_delivery SET state='DISPATCH_FAILED'")
            with self.assertRaises(RuntimeError):guarded_redeliver(w,'central','new:analysis','fixed',self.status,self.db,lambda _:False)
            self.assertEqual(m.db.execute('SELECT state FROM workflow_delivery').fetchone()[0],'DISPATCH_FAILED')
            guarded_redeliver(w,'central','new:analysis','fixed',self.status,self.db,lambda _:True)
            self.assertEqual(m.db.execute('SELECT state FROM workflow_delivery').fetchone()[0],'PENDING')
        finally:m.db.close()
    def test_dead_collector_does_not_register(self):
        with self.assertRaises(RuntimeError):begin(self.plan,self.db,self.status,lambda _:False)
        self.assertFalse(self.db.exists())
    def test_wrong_database_and_old_code_rejected(self):
        for key,value in [('database','wrong.db'),('runtimeHashes',{})]:
            with self.assertRaises(RuntimeError):begin(self.plan,self.db,{**self.status,key:value},lambda _:True)
        self.assertFalse(self.db.exists())
    def test_missing_analysis_rejected(self):
        self.plan['stages'].pop(0)
        with self.assertRaises(ValueError):begin(self.plan,self.db,self.status,lambda _:True)
    def test_entry_idempotent_single_ready_stage(self):
        for _ in range(2):begin(self.plan,self.db,self.status,lambda _:True)
        m=Manager(self.db)
        try:
            self.assertEqual(m.db.execute('select count(*) from jobs').fetchone()[0],4)
            self.assertEqual(m.db.execute("select count(*) from jobs where state='READY'").fetchone()[0],1)
            self.assertEqual(m.db.execute('select count(*) from workflow_delivery').fetchone()[0],1)
        finally:m.db.close()
    def test_rejection_repairs_producer_then_releases_fresh_review_only(self):
        begin(self.plan,self.db,self.status,lambda _:True)
        m=Manager(self.db);w=Workflow(m);file=Path(self.tmp.name)/'artifact';file.write_text('v1')
        def finish(actor,kind,turn):
            w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''),limit=10)
            job='new:'+kind;w.claim(actor,job);w.finish(actor,job,turn,[str(file)])
            peer=m.peer_reviews();peer.tx(lambda:peer.enqueue(actor,turn,[{'callId':turn,'timestamp':datetime.now(timezone.utc).isoformat()}]))
            w.reconcile();w.reconcile()
        try:
            finish('central','analysis','a');finish('sol','draft','d')
            w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''),limit=10)
            w.claim('central','new:final-review')
            with self.assertRaises(ValueError):w.request_revision('terra','new:final-review','bad')
            w.request_revision('central','new:final-review','missing requirement')
            self.assertEqual(m.job('new:draft')['state'],'PAUSED')
            self.assertEqual(m.job('new:prepare')['state'],'WAITING')
            self.assertEqual(m.job('new:final-review')['generation'],2)
            w.dispatch(run=lambda *a,**k:SimpleNamespace(returncode=0,stdout='queued',stderr=''),limit=10)
            w.retry('sol','new:draft');finish('sol','draft','d2')
            self.assertEqual(m.job('new:final-review')['state'],'READY')
            self.assertEqual(m.job('new:prepare')['state'],'WAITING')
            self.assertEqual(m.db.execute("select count(*) from workflow_delivery where purpose='review'").fetchone()[0],0)
        finally:m.db.close()
if __name__=='__main__':unittest.main()

