"""Explicit batch entry. No generic activity inference and no LLM polling."""
import argparse,json,subprocess,sqlite3,time,uuid
from pathlib import Path
from manager import Manager,DEFAULT_DB
from workflow import Workflow
from peer_collector import read_status,status_is_live,runtime_fingerprint

def require_ready(status, db, live=status_is_live):
    if not live(status) and live is status_is_live:
        # Cross-process query can be denied by the host sandbox. Require a fresh
        # nonce response from the collector, not a stale status or guessed PID.
        from peer_collector import atomic_write
        state=Path(__file__).with_name('state');nonce=uuid.uuid4().hex
        atomic_write(state/'collector-challenge.json',{'nonce':nonce,'at':time.time()})
        deadline=time.monotonic()+12
        while time.monotonic()<deadline:
            candidate=read_status(state/'peer-collector-status.json') or {}
            if candidate.get('state')=='running' and candidate.get('challengeAck')==nonce:
                status=candidate
                break
            time.sleep(.25)
        else:raise RuntimeError('collector did not answer readiness challenge')
    elif not live(status): raise RuntimeError('collector absent, stale or not live')
    if Path(status.get('database','')).resolve()!=Path(db).resolve():
        raise RuntimeError('collector database mismatch')
    if status.get('runtimeHashes')!=runtime_fingerprint():
        raise RuntimeError('collector loaded obsolete runtime; restart required')

def guarded_redeliver(workflow, actor, job, reason, status, db, live=status_is_live):
    if workflow.role_chain(job):require_ready(status,db,live)
    workflow.retry_delivery(actor,job,reason)

def validate_plan(plan):
    if not plan.get('id') or not plan.get('authorization') or plan.get('finalSubmit') is not False:
        raise ValueError('explicit authorized non-submit plan required')
    stages=plan.get('stages',[])
    if len({s.get('id') for s in stages})!=len(stages) or any(not s.get('id') or not s.get('task') for s in stages):
        raise ValueError('unique stage IDs and tasks required')
    if any(not 1<=s.get('timeoutSeconds',1800)<=86400 for s in stages):
        raise ValueError('invalid timeout')
    if plan.get('scope')=='source-intake':
        expected=[('analysis','search')]
    elif plan.get('scope')=='discovery-only':
        expected=([('analysis','central'),('analysis','sol'),('analysis','central')]
                  if plan.get('independentComparison') is True else [('analysis','central')])
    else:
        expected=[('analysis','central'),('draft','sol'),('final-review','central'),('prepare','terra')]
    if plan.get('scope') not in (None,'discovery-only','source-intake'): raise ValueError('unknown workflow scope')
    if plan.get('reviewPolicy')!='role-chain' or [(s.get('kind'),s.get('owner')) for s in stages] != expected:
        raise ValueError('stages must match authorized scope')

def check_restart_scope(plan, db):
    """Do not wake abandoned unrelated plans as a side effect of today's entry."""
    validate_plan(plan)
    if Path(db).resolve()!=Path(DEFAULT_DB).resolve():
        raise ValueError('launcher manages default DB only')
    if not Path(db).exists():return
    c=sqlite3.connect(Path(db).resolve().as_uri()+'?mode=ro',uri=True)
    try:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_stages'").fetchone():return
        rows=c.execute("SELECT j.id FROM jobs j JOIN workflow_stages s ON s.job=j.id WHERE s.plan<>? AND j.state NOT IN ('VERIFIED','HANDED_OFF','AWAITING_USER','CANCELLED')",(plan['id'],)).fetchall()
        # Retired plans preserve historical stage states. Match the lifecycle
        # fence instead of treating those preserved PAUSED rows as live work.
        manager=Manager(db)
        try:
            rows=[r for r in rows if not manager.closed(r[0])]
        finally:
            manager.db.close()
        if rows:raise RuntimeError('reconcile older active plans before restart: '+str([r[0] for r in rows]))
    finally:c.close()

def begin(plan, db, status, live=status_is_live):
    validate_plan(plan)
    if plan.get('reviewPolicy')!='role-chain': raise ValueError('role-chain required')
    stages=plan.get('stages',[])
    require_ready(status,db,live)
    m=Manager(db)
    try:
        w=Workflow(m);w.register(plan)
        return {'plan':plan['id'],'state':'REGISTERED','firstJob':plan['id']+':'+stages[0]['id'],
                'note':'Worker must claim before work; finish exact turn/files after work. Registration is not execution.'}
    finally:m.db.close()

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--file',required=True);p.add_argument('--db',default=str(DEFAULT_DB));p.add_argument('--start',action='store_true');a=p.parse_args()
    plan=json.loads(Path(a.file).read_text(encoding='utf-8-sig'))
    if a.start:
        check_restart_scope(plan,a.db)
        subprocess.run(['powershell','-NoProfile','-File',str(Path(__file__).with_name('start_peer_collector.ps1'))],check=True)
    print(json.dumps(begin(plan,a.db,read_status(Path(__file__).with_name('state')/'peer-collector-status.json')),ensure_ascii=False))
