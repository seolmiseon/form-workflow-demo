"""One-time migration explicitly requested by the user on 2026-10-23."""
import json
from pathlib import Path
from manager import Manager
from workflow import Workflow
m=Manager()
def migrate():
    ident='jobkorea-eight-20261023-v1'
    row=m.db.execute('SELECT body FROM workflow_plans WHERE id=?',(ident,)).fetchone()
    p=json.loads(row['body'])
    if p.get('reviewPolicy')!='role-chain':
        m.event('user','ROLE_CHAIN_POLICY_APPROVED',ident,{'previous':p,'policy':'role-chain'})
        p['reviewPolicy']='role-chain'
        p['authorization']+=' User explicitly requests Sol draft -> Astra cross-review -> Terra prepare -> user final check; no periodic model polling or peer fanout.'
        m.db.execute('UPDATE workflow_plans SET body=? WHERE id=?',(json.dumps(p,ensure_ascii=False),ident))
    m.db.execute("UPDATE workflow_delivery SET state='CANCELLED_POLICY' WHERE purpose='review' AND state='PENDING' AND job LIKE ?",(ident+':%',))
    return p
p=m.transaction(migrate)
Path(__file__).with_name('state').joinpath('jobkorea-eight-plan.json').write_text(json.dumps(p,ensure_ascii=False,indent=2),encoding='utf-8')
Workflow(m).reconcile()
print('ROLE_CHAIN_APPLIED')
