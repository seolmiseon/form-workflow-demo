import json, tempfile, unittest
from pathlib import Path
from workflow_status import read_snapshot

class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).parent); self.addCleanup(self.temp.cleanup)
        self.db=Path(self.temp.name)/'missing.sqlite3'
        self.s={'updated':100,'state':'running','database':str(self.db),'workflowJobs':[{'id':'a','state':'AWAITING_USER'},{'id':'b','state':'RUNNING'}]}
    def read(self):
        (self.db.parent/'peer-collector-status.json').write_text(json.dumps(self.s),encoding='utf-8')
        return read_snapshot(self.db,'a',now=105)
    def test_reads_without_database_and_filters(self):
        self.assertEqual(len(self.read()['jobs']),1); self.assertFalse(self.db.exists())
    def test_stale(self):
        self.s['updated']=0
        with self.assertRaises(ValueError):self.read()
    def test_future(self):
        self.s['updated']=106
        with self.assertRaises(ValueError):self.read()
    def test_degraded(self):
        self.s['state']='degraded'
        with self.assertRaises(ValueError):self.read()
    def test_wrong_db(self):
        self.s['database']=str(self.db.parent/'other.db')
        with self.assertRaises(ValueError):self.read()
    def test_old_collector(self):
        del self.s['workflowJobs']
        with self.assertRaises(ValueError):self.read()
    def test_missing_job(self):
        self.s['workflowJobs']=[]
        with self.assertRaises(ValueError):self.read()
if __name__=='__main__':unittest.main()

