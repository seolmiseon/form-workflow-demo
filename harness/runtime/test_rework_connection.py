from peer_test_fixtures import scoped_fixture
import tempfile,unittest
from pathlib import Path
from manager import Manager

class ReworkTest(unittest.TestCase):
 def test_reject_repair_two_reviews_and_stale_owner_guards(self):
  with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
   m=Manager(Path(tmp)/'db');p=scoped_fixture(m.peer_reviews())
   old=p.tx(lambda:p.enqueue('central','original',[{'callId':'first'}]))
   version=p.next('sol','review1')['version'];e={'checked':['fixture'],'reason':'defect'}
   p.verdict('sol',old,version,'REVISE',e)
   m.sync_rework();m.sync_rework()
   self.assertEqual(m.db.execute('SELECT COUNT(*) FROM rework_requests').fetchone()[0],1)
   with self.assertRaises(ValueError):m.rework('sol',old,'claim')
   m.rework('central',old,'claim')
   with self.assertRaises(ValueError):m.rework('central',old,'submit',old)
   new=p.tx(lambda:p.enqueue('central','revision',[{'callId':'new'}]))
   m.rework('central',old,'submit',new)
   lineage=m.db.execute('SELECT logical_work,revision FROM work_lineage WHERE observed_work=?',(new,)).fetchone()
   self.assertEqual((lineage['logical_work'],lineage['revision']),(old,1))
   # Finish outstanding old review, then verify a fresh revision.
   p.next('terra','r-old');p.verdict('terra',old,version,'PASS',e)
   v=p.next('sol','r-new')['version'];p.verdict('sol',new,v,'PASS',e)
   m.sync_rework();self.assertEqual(m.db.execute('SELECT state FROM rework_requests WHERE parent=?',(old,)).fetchone()[0],'REVIEW')
   p.next('terra','r-new2');p.verdict('terra',new,v,'PASS',e)
   m.sync_rework();self.assertEqual(m.db.execute('SELECT state FROM rework_requests WHERE parent=?',(old,)).fetchone()[0],'REVISION_ACCEPTED')
   self.assertEqual(m.db.execute('SELECT state FROM work WHERE id=?',(old,)).fetchone()[0],'REVIEW_CONFLICT')
   m.db.close()

 def test_rejected_revision_reuses_one_logical_work_request(self):
  with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
   m=Manager(Path(tmp)/'db');p=scoped_fixture(m.peer_reviews())
   original=p.tx(lambda:p.enqueue('central','original',[{'callId':'first'}]))
   version=p.next('sol','root-review')['version']
   p.verdict('sol',original,version,'REVISE',{'checked':['fixture'],'reason':'repair'})
   p.next('terra','root-review-2')
   p.verdict('terra',original,version,'REVISE',{'checked':['fixture'],'reason':'repair'})
   m.sync_rework();m.rework('central',original,'claim')
   revision=p.tx(lambda:p.enqueue('central','revision-1',[{'callId':'revision'}]))
   m.rework('central',original,'submit',revision)
   for actor in ('sol','terra'):
    v=p.next(actor,'review-'+actor)['version']
    p.verdict(actor,revision,v,'REVISE',{'checked':['fixture'],'reason':'still wrong'})
   m.sync_rework()
   request=m.db.execute('SELECT state,revision,revision_work FROM rework_requests WHERE parent=?',(original,)).fetchone()
   self.assertEqual((request['state'],request['revision'],request['revision_work']),('READY',2,None))
   self.assertEqual(m.db.execute('SELECT COUNT(*) FROM rework_requests').fetchone()[0],1)
   self.assertEqual(m.db.execute('SELECT logical_work FROM work_lineage WHERE observed_work=?',(revision,)).fetchone()[0],original)
   m.db.close()

 def test_completed_review_does_not_create_a_new_logical_work(self):
  with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
   m=Manager(Path(tmp)/'db');p=scoped_fixture(m.peer_reviews())
   original=p.tx(lambda:p.enqueue('central','original',[{'callId':'first'}]))
   for actor in ('sol','terra'):
    version=p.next(actor,'review-'+actor)['version']
    p.verdict(actor,original,version,'PASS',{'checked':['fixture'],'reason':'complete'})
   m.sync_rework()
   self.assertEqual(m.db.execute('SELECT COUNT(*) FROM work').fetchone()[0],1)
   self.assertEqual(m.db.execute('SELECT COUNT(*) FROM rework_requests').fetchone()[0],0)
   trace=m.trace(original)
   self.assertEqual(trace['logicalWork'],original)
   self.assertEqual(trace['observations'],[{'observed_work':original,'logical_work':original,'revision':0}])
   self.assertEqual([e['kind'] for e in trace['events']].count('PEER_WORK_OBSERVED'),1)
   self.assertEqual(m.db.execute('SELECT state FROM work WHERE id=?',(original,)).fetchone()[0],'PEER_REVIEW_ACCEPTED')
   m.db.close()

if __name__=='__main__':unittest.main()
