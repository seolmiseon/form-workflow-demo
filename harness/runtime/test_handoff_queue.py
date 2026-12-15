from peer_test_fixtures import scoped_fixture
import unittest,tempfile,hashlib,json
from pathlib import Path
from manager import Manager
from handoff_queue import Handoffs
class HandoffTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(dir=Path(__file__).parent);self.file=Path(self.tmp.name)/'source.txt';self.file.write_text('approved')
  self.m=Manager(':memory:');self.p=scoped_fixture(self.m.peer_reviews());self.h=Handoffs(self.m)
  self.w=self.p.tx(lambda:self.p.enqueue('central','t',[{'callId':'a'}]));self.v=self.m.db.execute('select version from work').fetchone()[0]
  self.body={'task':'Read and verify the exact artifact','finalSubmit':False,'expectedResult':str(Path(self.tmp.name)/'result.json'),'files':[{'path':str(self.file),'sha256':hashlib.sha256(self.file.read_bytes()).hexdigest()}]}
 def tearDown(self):self.m.db.close();self.tmp.cleanup()
 def accept(self):
  for actor in ['sol','terra']:
   self.p.next(actor,'r'+actor);self.p.verdict(actor,self.w,self.v,'PASS',{'checked':[str(self.file)],'reason':'read actual file'})
 def reg(self):return self.h.register('central',self.w,self.v,'terra','draft-execution',self.body)
 def test_accept_generates_consumable_once(self):
  ident=self.reg();self.assertEqual(self.h.pending('terra'),[]);self.accept();self.h.sync()
  self.assertEqual(len(self.h.pending('terra')),1);self.assertEqual(self.reg(),ident);self.h.sync();self.assertEqual(len(self.h.pending('terra')),1)
 def test_no_implicit_execution(self):
  self.accept();self.h.sync();self.assertEqual(self.h.pending('terra'),[])
 def test_stale_blocks_claim(self):
  ident=self.reg();self.accept();self.file.write_text('changed')
  with self.assertRaises(ValueError):self.h.claim('terra',ident)
 def test_unreviewed_cannot_claim(self):
  ident=self.reg()
  with self.assertRaises(ValueError):self.h.claim('terra',ident)
 def test_wrong_owner(self):
  ident=self.reg();self.accept()
  with self.assertRaises(ValueError):self.h.claim('sol',ident)
 def test_claim_not_completion_and_independent_result(self):
  ident=self.reg();self.accept();self.assertEqual(self.h.claim('terra',ident)['state'],'CLAIMED')
  result=Path(self.tmp.name)/'result.json';result.write_text('{}');self.h.result('terra',ident,result)
  ev={'checked':[str(result)],'reason':'independent original and result comparison'}
  with self.assertRaises(ValueError):self.h.verify('terra',ident,True,ev)
  self.h.verify('sol',ident,True,ev);self.assertEqual(self.m.db.execute('select state from handoffs').fetchone()[0],'VERIFIED')
 def test_reject_blocks_execution(self):
  ident=self.reg();v=self.p.next('sol','r')['version'];self.p.verdict('sol',self.w,v,'REVISE',{'checked':[str(self.file)],'reason':'broken'})
  self.p.next('terra','r2');self.p.verdict('terra',self.w,v,'PASS',{'checked':[str(self.file)],'reason':'ok'})
  with self.assertRaises(ValueError):self.h.claim('terra',ident)
 def test_revise_automatically_routes_owner_once(self):
  v=self.p.next('sol','r')['version'];self.p.verdict('sol',self.w,v,'REVISE',{'checked':[str(self.file)],'reason':'needs repair'})
  self.h.sync();self.h.sync();rows=self.h.pending('central');self.assertEqual(len(rows),1);self.assertEqual(rows[0]['kind'],'review')
 def test_result_wrong_path_rejected(self):
  ident=self.reg();self.accept();self.h.claim('terra',ident)
  wrong=Path(self.tmp.name)/'wrong.json';wrong.write_text('{}')
  with self.assertRaises(ValueError):self.h.result('terra',ident,wrong)
 def test_two_rejections_preserved(self):
  for actor in ['sol','terra']:
   v=self.p.next(actor,actor)['version'];self.p.verdict(actor,self.w,v,'REVISE',{'checked':[str(self.file)],'reason':actor+' defect'});self.h.sync()
  rows=self.h.pending('central');self.assertEqual(len(rows),1);self.assertEqual(len(json.loads(rows[0]['body'])['reviewEvidence']),2)
 def test_rejected_result_returns_to_same_recipient(self):
  ident=self.reg();self.accept();self.h.claim('terra',ident)
  result=Path(self.tmp.name)/'result.json';result.write_text('{}');self.h.result('terra',ident,result)
  self.h.verify('sol',ident,False,{'checked':[str(result)],'reason':'repair required'})
  self.h.sync();rows=self.h.pending('terra');self.assertEqual(len(rows),1);self.assertEqual(rows[0]['id'],ident);self.assertEqual(rows[0]['state'],'READY');self.assertIsNone(rows[0]['claimed']);self.assertIsNone(rows[0]['result'])
  self.h.claim('terra',ident);self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM handoff_attempts WHERE id=?',(ident,)).fetchone()[0],2)
  self.assertEqual(self.m.db.execute('SELECT verdict FROM handoff_attempts WHERE id=? AND attempt=1',(ident,)).fetchone()[0],'REVISE')
 def test_result_auto_routes_independent_review_without_recursion(self):
  ident=self.reg();self.accept();self.h.claim('terra',ident)
  result=Path(self.tmp.name)/'result.json';result.write_text('{}');self.h.result('terra',ident,result)
  tickets=self.h.pending('central');self.assertEqual(len(tickets),1);ticket=tickets[0]
  self.assertEqual(ticket['kind'],'result-review');self.h.claim('central',ticket['id'])
  with self.assertRaises(ValueError):self.h.result('central',ticket['id'],result)
  self.h.verify('central',ident,True,{'checked':[str(result)],'reason':'actual independent comparison'})
  self.assertEqual(self.h.pending('central'),[])
 def test_retry_result_creates_new_review_ticket(self):
  ident=self.reg();self.accept();result=Path(self.tmp.name)/'result.json'
  for n in [1,2]:
   self.h.claim('terra',ident);result.write_text(str(n));self.h.result('terra',ident,result)
   tickets=self.h.pending('central');self.assertEqual(len(tickets),1)
   self.h.verify('central',ident,n==2,{'checked':[str(result)],'reason':'attempt review'})
  self.assertEqual(self.m.db.execute("SELECT COUNT(*) FROM handoffs WHERE kind='result-review'").fetchone()[0],2)
 def test_result_ticket_failure_rolls_back(self):
  import sqlite3
  ident=self.reg();self.accept();self.h.claim('terra',ident);result=Path(self.tmp.name)/'result.json';result.write_text('{}')
  self.m.db.execute("CREATE TRIGGER fail_ticket BEFORE INSERT ON handoffs WHEN NEW.kind='result-review' BEGIN SELECT RAISE(ABORT,'test failure'); END")
  with self.assertRaises(sqlite3.IntegrityError):self.h.result('terra',ident,result)
  row=self.m.db.execute('SELECT state,result FROM handoffs WHERE id=?',(ident,)).fetchone();self.assertEqual(row['state'],'CLAIMED');self.assertIsNone(row['result'])
  self.assertIsNone(self.m.db.execute('SELECT result FROM handoff_attempts WHERE id=?',(ident,)).fetchone()[0])
 def test_verify_ticket_failure_rolls_back(self):
  import sqlite3
  ident=self.reg();self.accept();self.h.claim('terra',ident);result=Path(self.tmp.name)/'result.json';result.write_text('{}');self.h.result('terra',ident,result)
  self.m.db.execute("CREATE TRIGGER fail_close BEFORE UPDATE ON handoffs WHEN OLD.kind='result-review' BEGIN SELECT RAISE(ABORT,'test failure'); END")
  with self.assertRaises(sqlite3.IntegrityError):self.h.verify('central',ident,True,{'checked':[str(result)],'reason':'review'})
  self.assertEqual(self.m.db.execute('SELECT state FROM handoffs WHERE id=?',(ident,)).fetchone()[0],'RESULT_REVIEW')
  self.assertIsNone(self.m.db.execute('SELECT verdict FROM handoff_attempts WHERE id=?',(ident,)).fetchone()[0])
 def test_final_submit_forbidden(self):
  self.body['finalSubmit']=True
  with self.assertRaises(ValueError):self.reg()
if __name__=='__main__':unittest.main()
