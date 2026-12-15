import hashlib,json,tempfile,unittest,sqlite3
from pathlib import Path
from manager import Manager
from workflow import Workflow
from outbox_adapter import OutboxAdapter

class TerminalLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.m=Manager(self.root/'db');self.w=Workflow(self.m)
        self.w.register({'id':'p','authorization':'test','finalSubmit':False,'reviewPolicy':'role-chain','stages':[
            {'id':k,'kind':k,'owner':o,'task':'test'} for k,o in [('analysis','central'),('draft','sol'),('final-review','central'),('prepare','terra')]]})
    def tearDown(self):
        self.m.db.close();self.tmp.cleanup()
    def bind(self,name='e.txt'):
        p=self.root/name;p.write_text('{"id":"old"}\n')
        f={'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
        self.m.db.execute('UPDATE workflow_stages SET files=? WHERE job=?',(json.dumps([f]),'p:analysis'))
        return p,f
    def test_submitted_plan_never_reopens_or_dispatches(self):
        p,f=self.bind();self.m.db.execute("UPDATE jobs SET state='HANDED_OFF'")
        self.m.incident('p:analysis','OLD','central','test')
        self.m.db.execute("UPDATE jobs SET state='CANCELLED' WHERE id='p:prepare'")
        p.write_text('changed')
        for _ in range(3):self.w.reconcile();self.m.tick()
        self.assertEqual(self.m.job('p:analysis')['state'],'HANDED_OFF')
        self.assertEqual(self.m.db.execute("SELECT count(*) FROM recovery_leases WHERE state='PENDING'").fetchone()[0],0)
        self.assertEqual(OutboxAdapter(self.m).reserve(10),[])
        self.assertEqual(self.w.dispatch(run=lambda *a,**k:self.fail('must not send')),0)
        self.assertEqual(self.m.db.execute("SELECT count(*) FROM workflow_delivery WHERE purpose='repair'").fetchone()[0],0)
    def test_cancelled_sql_and_pause_are_fenced(self):
        self.m.db.execute("UPDATE jobs SET state='CANCELLED' WHERE id='p:analysis'")
        with self.assertRaises(ValueError):self.m.apply({'actor':'central','action':'pause','job':'p:analysis'})
        with self.assertRaises(sqlite3.IntegrityError):self.m.db.execute("UPDATE jobs SET state='WAITING',generation=2 WHERE id='p:analysis'")
    def test_rejection_cannot_reopen_closed_plan(self):
        self.m.db.execute("UPDATE jobs SET state='HANDED_OFF' WHERE id='p:draft'")
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id='p:final-review'")
        self.m.db.execute("UPDATE jobs SET state='CANCELLED' WHERE id='p:prepare'")
        with self.assertRaises(ValueError):self.w.request_revision('central','p:final-review','bad draft')
        self.assertEqual(self.m.job('p:prepare')['generation'],1)
    def test_report_closed_is_audit_only(self):
        self.m.db.execute("UPDATE jobs SET state='CANCELLED' WHERE id='p:prepare'")
        self.m.apply({'actor':'central','action':'report','job':'p:analysis','kind':'FYI','evidence':'submitted'})
        self.assertEqual(self.m.db.execute('SELECT count(*) FROM recovery_leases').fetchone()[0],0)
    def test_ledger_append_is_not_correction(self):
        p,f=self.bind('experience-ledger.jsonl')
        with p.open('a') as out:out.write('{"id":"new"}\n')
        self.assertTrue(self.w.bound_file_current(f))
        with p.open('a') as out:out.write('{"id":"corrected","supersedes":"old"}\n')
        self.assertFalse(self.w.bound_file_current(f))
    def test_active_payload_change_still_blocks(self):
        p,f=self.bind();self.m.db.execute("UPDATE jobs SET state='HANDED_OFF' WHERE id='p:analysis'")
        p.write_text('unapproved');self.w.reconcile()
        self.assertEqual(self.m.job('p:analysis')['state'],'PAUSED')
    def test_only_seventh_item_pending_others_preserved(self):
        from batch_continuation import Continuation
        cont=Continuation(self.m)
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id='p:prepare'")
        items={str(i):{'state':'PENDING' if i==7 else 'VERIFIED','evidence':[],'reason':'test'} for i in range(1,11)}
        p=self.root/'manifest.json';p.write_text('{}')
        self.m.db.execute('INSERT INTO prepare_batches VALUES(?,?,?,?,?,0)',('p:prepare',1,str(p),hashlib.sha256(p.read_bytes()).hexdigest(),json.dumps(items)))
        self.assertFalse(self.m.closed('p:prepare'))
        self.assertEqual(json.loads(self.m.db.execute('SELECT items FROM prepare_batches').fetchone()[0]),items)
        with self.assertRaises(ValueError):cont.checkpoint('terra','p:prepare','1','BLOCKED',[str(p)],'must preserve')
        self.assertEqual(json.loads(self.m.db.execute('SELECT items FROM prepare_batches').fetchone()[0]),items)

    def test_completed_ancestors_frozen_with_blocked_prepare(self):
        from batch_continuation import Continuation
        Continuation(self.m)
        p,f=self.bind('variants.json')
        self.m.db.execute("UPDATE jobs SET state='HANDED_OFF'")
        self.m.db.execute("UPDATE workflow_stages SET work='historical-result' WHERE job<>'p:prepare'")
        self.m.db.execute("UPDATE jobs SET state='AWAITING_USER' WHERE id='p:prepare'")
        self.m.db.execute('INSERT INTO prepare_batches VALUES(?,?,?,?,?,0)',
            ('p:prepare',1,str(p),f['sha256'],json.dumps({'one':{'state':'BLOCKED','reason':'attachment binding missing'}})))
        p.write_text('new approved portfolio registry')
        for _ in range(3): self.w.reconcile(); self.m.tick()
        for job in ['p:analysis','p:draft','p:final-review']:
            self.assertTrue(self.m.closed(job))
            self.assertEqual(self.m.job(job)['state'],'HANDED_OFF')
        self.assertFalse(self.m.closed('p:prepare'))
        self.assertEqual(self.m.job('p:prepare')['state'],'AWAITING_USER')
        self.assertEqual(self.m.db.execute("SELECT count(*) FROM events WHERE kind='WORKFLOW_SOURCE_STALE'").fetchone()[0],0)

if __name__=='__main__':unittest.main()

