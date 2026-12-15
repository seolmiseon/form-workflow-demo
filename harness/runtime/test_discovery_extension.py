import unittest, tempfile, json, hashlib, copy
from pathlib import Path
from manager import Manager
from workflow import Workflow

class DiscoveryExtensionTests(unittest.TestCase):
    def test_append_is_atomic_idempotent_and_preserves_original(self):
        with tempfile.TemporaryDirectory() as d:
            m=Manager(Path(d)/'test.db'); w=Workflow(m)
            p=dict(id='discovery',scope='discovery-only',reviewPolicy='role-chain',finalSubmit=False,authorization='search',stages=[dict(id='analysis',kind='analysis',owner='central',task='search')])
            w.register(p); m.db.execute("UPDATE jobs SET state='RUNNING' WHERE id='discovery:analysis'")
            before=dict(m.job('discovery:analysis'))
            body=m.db.execute('SELECT body FROM workflow_plans').fetchone()[0]
            req=dict(generation=1,authorization='user requests independent comparison',expectedPlanSha256=hashlib.sha256(body.encode()).hexdigest(),stages=[dict(id='independent-analysis',kind='analysis',owner='sol',task='independent analysis'),dict(id='comparison',kind='analysis',owner='central',task='compare')])
            bad=copy.deepcopy(req); bad['stages'][0]['kind']='draft'
            with self.assertRaises(ValueError):w.extend_discovery('central','discovery:analysis',bad)
            self.assertEqual(m.db.execute('SELECT count(*) FROM jobs').fetchone()[0],1)
            stale={**req,'generation':2}
            with self.assertRaises(ValueError):w.extend_discovery('central','discovery:analysis',stale)
            self.assertEqual(w.extend_discovery('central','discovery:analysis',req)['state'],'EXTENDED')
            self.assertEqual(w.extend_discovery('central','discovery:analysis',req)['state'],'ALREADY_EXTENDED')
            self.assertEqual(dict(m.job('discovery:analysis')),before)
            self.assertEqual(m.db.execute('SELECT count(*) FROM workflow_plans').fetchone()[0],1)
            self.assertEqual(m.job('discovery:independent-analysis')['state'],'WAITING')
            m.db.execute("UPDATE jobs SET state='CANCELLED' WHERE id='discovery:comparison'")
            with self.assertRaises(ValueError):w.extend_discovery('central','discovery:analysis',req)
            m.db.close()
