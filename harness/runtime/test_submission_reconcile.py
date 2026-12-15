import json
import tempfile
import unittest
from pathlib import Path
from manager import Manager
from workflow import Workflow

class SubmissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.m = Manager(str(Path(self.tmp.name) / 'test.db'))
        self.w = Workflow(self.m)
        self.w.register({'id':'botem','authorization':'user','finalSubmit':False,
                         'stages':[{'id':'prepare','kind':'prepare','owner':'terra','task':'save'}]})
        self.m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id='botem:prepare'")
        self.e = {'job':'botem:prepare','generation':1,'confirmedBy':'user','submitted':True,
                  'company':'보탬','resumeId':'31696546','userStatement':'제출완료',
                  'sourceThread':'test','confirmedAt':'2026-10-29'}
        self.path = Path(self.tmp.name) / 'evidence.json'
    def tearDown(self):
        self.m.db.close()
        self.tmp.cleanup()
    def close(self):
        self.path.write_text(json.dumps(self.e),encoding='utf-8')
        return self.w.close_submitted('central','botem:prepare',self.path)
    def test_closes_without_fabricating_verification_and_is_idempotent(self):
        self.assertFalse(self.close()['automationVerified'])
        self.w.reconcile()
        self.assertEqual(self.m.job('botem:prepare')['state'],'CANCELLED')
        self.assertEqual(self.m.db.execute('SELECT COUNT(*) FROM workflow_results').fetchone()[0],0)
        self.assertTrue(self.close()['alreadyRecorded'])
        with self.assertRaises(ValueError):
            self.w.finish('terra','botem:prepare','late-turn',[str(self.path)])
    def test_rejects_wrong_job_generation_and_nonconfirmation(self):
        for key,value in [('job','other'),('generation',2),('submitted',False)]:
            old=self.e[key];self.e[key]=value
            with self.assertRaises(ValueError):self.close()
            self.e[key]=old
        self.assertEqual(self.m.job('botem:prepare')['state'],'RUNNING')
    def test_cancels_pending_delivery(self):
        self.close()
        self.assertEqual(self.m.db.execute('SELECT state FROM workflow_delivery').fetchone()[0],'CANCELLED')

if __name__ == '__main__':unittest.main()

