from peer_test_fixtures import scoped_fixture
import tempfile
import unittest
from pathlib import Path
from manager import Manager
from peer_loop import Loop
from adopt_peer_queue import migrate

class Integration(unittest.TestCase):
 def test_adoption_and_verdict_share_manager_transaction(self):
  with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
   source=Path(tmp)/'old'; target=Path(tmp)/'new'
   old=scoped_fixture(Loop(source))
   old.mark_turn('central','maintenance-turn','maintenance','queue polling only')
   work=old.tx(lambda:old.enqueue('central','t',[{'callId':'x'}]))
   old.next('sol','s')
   old.db.close()
   migrate(source,target)
   m=Manager(target);p=m.peer_reviews()
   self.assertIs(p.db,m.db)
   self.assertEqual(m.db.execute("SELECT purpose FROM turn_purposes WHERE actor=? AND turn=?",
                                 ('central','maintenance-turn')).fetchone()[0],'maintenance')
   with self.assertRaises(ValueError): p.next('sol','s',work)
   p=scoped_fixture(p)
   p.fixture_seed('central','t',work)
   version=p.next('sol','s',work)['version']
   p.verdict('sol',work,version,'REVISE',{'checked':['source'],'reason':'defect'})
   self.assertEqual(m.db.execute("SELECT COUNT(*) FROM events WHERE kind='PEER_REVIEW_RECORDED'").fetchone()[0],1)
   self.assertEqual(m.status()['work'][0]['state'],'WAITING_REVIEWS')
   legacy=Loop(source)
   with self.assertRaises(Exception):legacy.next('terra','t2')
   legacy.db.close();m.db.close()

if __name__=='__main__':unittest.main()
