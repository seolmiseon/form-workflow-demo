"""Opt-in prepare continuation. Native turn events are liveness, never success.
Only a registered running prepare owner can be resumed. No peer fanout.
"""
import argparse
import hashlib
import json
import subprocess
from cli_runtime import codex_executable, activate_queued_delivery
import time
from datetime import datetime
from pathlib import Path
from manager import Manager, DEFAULT_DB
from peer_loop import PEERS, row_time
from outbox_adapter import THREADS
from platform_completion import verify as verify_platform_completion, CompletionRejected, environment


def latest_turn(path):
    # Bounded read. Missing/oversized active-turn history is UNKNOWN, not idle.
    path = Path(path)
    with path.open('rb') as f:
        offset = max(0, path.stat().st_size - 2 * 1024 * 1024)
        f.seek(offset)
        if offset: f.readline()
        rows = f.read().splitlines()
    last = None
    for line in rows:
        try: row = json.loads(line)
        except ValueError: continue
        p = row.get('payload', {})
        if row.get('type') != 'event_msg': continue
        if p.get('type') not in ('task_started', 'task_complete', 'turn_aborted'): continue
        at, turn = row_time(row), p.get('turn_id')
        if at is not None and turn:
            last = {'turn': turn, 'at': at, 'state': p['type']}
    return last


def approved_target(manifest, company):
    rows = [row for row in manifest.get('companies', [])
            if isinstance(row, dict) and row.get('company') == company]
    if len(rows) != 1:
        return None
    return {**rows[0], 'portfolio': rows[0].get('portfolio', manifest.get('portfolio'))}


def attachment_delta(previous, current):
    if not previous or not current or not current.get('resumeId'):
        return None
    changed = {key for key in previous.keys() | current.keys()
               if previous.get(key) != current.get(key)}
    if changed != {'portfolio'}:
        return None
    attachment = current['portfolio']
    if not isinstance(attachment, dict) or not attachment.get('path'):
        return None
    path = Path(attachment['path'])
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != attachment.get('sha256'):
        return None
    return {'resumeId': current['resumeId'], 'replaceOnly': {'portfolio': attachment}}


class Continuation:
    def __init__(self, manager):
        self.m, self.db = manager, manager.db
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS prepare_batches(
          job TEXT, generation INTEGER, manifest TEXT, manifest_hash TEXT,
          items TEXT, revision INTEGER DEFAULT 0, PRIMARY KEY(job,generation));
        CREATE TABLE IF NOT EXISTS prepare_resumes(
          job TEXT,generation INTEGER,revision INTEGER,turn TEXT,state TEXT,
          created REAL,receipt TEXT,PRIMARY KEY(job,generation,revision));
        """)

    def check_registered_release(self, job, path, digest):
        parent = self.db.execute("SELECT s.files FROM jobs j JOIN workflow_stages s ON s.job=j.dependency WHERE j.id=?", (job,)).fetchone()
        if parent is None:
            return
        releases = [f for f in json.loads(parent['files'] or '[]') if Path(f['path']).name == 'release-manifest.json']
        if len(releases) != 1 or Path(releases[0]['path']).resolve() != Path(path).resolve() or releases[0]['sha256'] != digest:
            raise ValueError('prepare release differs from registered approval')

    def enroll(self, job, manifest, companies):
        from workflow import Workflow
        j = self.m.job(job)
        s = self.db.execute('SELECT spec FROM workflow_stages WHERE job=?', (job,)).fetchone()
        if j['state'] != 'RUNNING' or not s or json.loads(s[0])['kind'] != 'prepare' or not Workflow(self.m).role_chain(job):
            raise ValueError('running authorized role-chain prepare required')
        if not companies or len(companies) != len(set(companies)): raise ValueError('unique companies required')
        p = Path(manifest).resolve(strict=True)
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        self.check_registered_release(job, p, digest)
        items = {c: {'state': 'PENDING', 'evidence': [], 'reason': ''} for c in companies}
        prior = self.db.execute('SELECT items,manifest,manifest_hash FROM prepare_batches WHERE job=? AND generation<? ORDER BY generation DESC LIMIT 1',
                                (job,j['generation'])).fetchone()
        previous_manifest = {}
        if prior:
            old_path = Path(prior['manifest'])
            if old_path.is_file():
                raw = old_path.read_bytes()
                if hashlib.sha256(raw).hexdigest() == prior['manifest_hash']:
                    previous_manifest = json.loads(raw)
        current_manifest = json.loads(p.read_bytes())
        for company, item in (json.loads(prior['items']) if prior else {}).items():
            if company not in items or item.get('state')!='VERIFIED':
                continue
            evidence=item.get('evidence',[])
            if not evidence or not all(Path(e['path']).is_file() and hashlib.sha256(Path(e['path']).read_bytes()).hexdigest()==e['sha256'] for e in evidence):
                continue
            delta = attachment_delta(approved_target(previous_manifest, company),
                                     approved_target(current_manifest, company))
            if delta:
                items[company]['fieldTask'] = delta
                continue
            try:
                verify_platform_completion(p,company,[e['path'] for e in evidence])
            except CompletionRejected:
                continue
            items[company]=item
        self.db.execute('INSERT INTO prepare_batches VALUES(?,?,?,?,?,0)',
          (job, j['generation'], str(p), digest, json.dumps(items)))
        self.m.event('controller', 'PREPARE_BATCH_ENROLLED', job, {'companies': companies,'pending':[c for c in companies if items[c]['state']=='PENDING']})

    def adopt_registered(self, job=None):
        # Derive only from a verified predecessor's exact, hash-bound manifest.
        # This removes a manual enrollment step on future application batches.
        rows=self.db.execute("""SELECT j.id,j.generation,p.files FROM jobs j
          JOIN workflow_stages s ON s.job=j.id JOIN jobs parent ON parent.id=j.dependency
          JOIN workflow_stages p ON p.job=parent.id
          WHERE j.state='RUNNING' AND parent.state IN ('VERIFIED','HANDED_OFF')
            AND json_extract(s.spec,'$.kind')='prepare' AND (? IS NULL OR j.id=?)
            AND NOT EXISTS(SELECT 1 FROM prepare_batches b WHERE b.job=j.id AND b.generation=j.generation)""",(job,job)).fetchall()
        for row in rows:
            candidates=[f for f in json.loads(row['files'] or '[]') if Path(f['path']).name=='release-manifest.json']
            if len(candidates)!=1: continue
            f=candidates[0];p=Path(f['path'])
            if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest()!=f['sha256']: continue
            data=json.loads(p.read_text(encoding='utf-8-sig'))
            apps=data.get('applications',[])
            companies=[Path(a['resume']).parent.name for a in apps if a.get('contentVerdict')=='PASS']
            # Final-review manifests use an explicit approved company list.
            # It is already protected by the predecessor's registered hash, so
            # accepting it here preserves the same exact-source boundary as
            # the legacy per-application manifest shape.
            if not companies:
                declared=data.get('companies',[])
                if isinstance(declared,list) and all(isinstance(c,str) and c.strip() for c in declared):
                    companies=declared
                elif isinstance(declared,list) and declared and all(isinstance(c,dict) and c.get('company') for c in declared):
                    companies=[c['company'] for c in declared]
            if companies:self.enroll(row['id'],p,companies)

    def checkpoint(self, actor, job, company, state, paths, reason):
        if state not in ('VERIFIED','BLOCKED'): raise ValueError('terminal item state required')
        def update():
            j = self.m.job(job)
            if j['owner'] != actor or j['state'] != 'RUNNING': raise ValueError('running owner required')
            b = self.db.execute('SELECT * FROM prepare_batches WHERE job=? AND generation=?', (job,j['generation'])).fetchone()
            if not b: raise ValueError('batch missing')
            items = json.loads(b['items'])
            if company not in items or not reason.strip() or not paths: raise ValueError('company and evidence required')
            evidence = []
            for path in paths:
                p = Path(path).resolve(strict=True)
                evidence.append({'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()})
            if hashlib.sha256(Path(b['manifest']).read_bytes()).hexdigest()!=b['manifest_hash']:
                raise ValueError('stale prepare manifest')
            verdict = None
            if state == 'VERIFIED':
                verdict = verify_platform_completion(b['manifest'],company,[e['path'] for e in evidence])
            value = {'state':state,'evidence':evidence,'reason':reason}
            if state == 'BLOCKED': value['blockerClassificationVersion'] = 2
            if items[company] == value: return
            previous = items[company]
            if previous['state'] == 'BLOCKED' and state == 'VERIFIED':
                # A temporary blocker is not a successful terminal result.
                # Accept only a newly observed, platform-validated saved state;
                # retain the full old checkpoint in the append-only audit log.
                report = json.loads(Path(verdict['report']).read_text(encoding='utf-8-sig'))
                observed = datetime.fromisoformat(report['verifiedAt'].replace('Z','+00:00')).timestamp()
                blocked_at = previous.get('recordedAt')
                if blocked_at is None:
                    for event in self.db.execute("SELECT at,detail FROM events WHERE job=? AND kind='PREPARE_ITEM_RECORDED' ORDER BY id DESC", (job,)):
                        detail = json.loads(event['detail'])
                        if detail.get('company') == company and detail.get('state') == 'BLOCKED' and detail.get('evidence') == previous.get('evidence'):
                            blocked_at = event['at']; break
                if blocked_at is None or observed <= blocked_at:
                    raise CompletionRejected('repaired saved evidence must be newer than the blocked checkpoint')
                self.m.event(actor,'PREPARE_ITEM_REPAIRED',job,{'company':company,'generation':j['generation'],'previous':previous,'replacement':value,'verifiedAt':report['verifiedAt']})
            elif previous['state'] != 'PENDING':
                raise ValueError('terminal item immutable; repair requires explicit new version')
            items[company] = value
            self.db.execute('UPDATE prepare_batches SET items=?,revision=revision+1 WHERE job=? AND generation=?',
               (json.dumps(items),job,j['generation']))
            self.m.event(actor,'PREPARE_ITEM_RECORDED',job,{'generation':j['generation'],'company':company,'state':state,'evidence':evidence})
        try:
            self.m.transaction(update)
        except CompletionRejected as exc:
            self.record_repair(job, actor, str(exc), company, paths)
            raise

    def record_repair(self, job, actor, reason, company=None, paths=None):
        # Persist AFTER rejected checkpoint rolls back. One existing owner lane.
        def record():
            j=self.m.job(job)
            if j['owner']!=actor or j['state']!='RUNNING': return
            detail=json.dumps({'company':company,'reason':reason,'paths':paths or [],
                'requiredAction':'Inspect failed fields; repair within existing authorization; save and reread. Do not submit.'},ensure_ascii=False)
            self.m.incident(job,'PLATFORM_COMPLETION_REJECTED',actor,detail)
        self.m.transaction(record)

    def progress(self, actor, job, generation, company, step, last_success, evidence):
        if step not in ('open','input','attach','save','reread','compare') or not evidence or not last_success:
            raise ValueError('observed step, last success and evidence required')
        def record():
            j=self.m.job(job)
            row=self.db.execute('SELECT items FROM prepare_batches WHERE job=? AND generation=?',(job,generation)).fetchone()
            if j['owner']!=actor or j['state']!='RUNNING' or j['generation']!=generation or not row:
                raise ValueError('current running owner required')
            item=json.loads(row[0]).get(company)
            if not item or item['state']=='VERIFIED': raise ValueError('unfinished authorized company required')
            detail=dict(generation=generation,company=company,step=step,lastSuccess=last_success,evidence=evidence)
            previous=self.latest_progress(job,generation)
            if previous and all(json.loads(previous['detail'])[k]==detail[k] for k in ('company','step','lastSuccess')): return
            self.m.event(actor,'PREPARE_STEP_PROGRESS',job,detail)
        self.m.transaction(record)

    def latest_progress(self,job,generation):
        return self.db.execute("""SELECT id,at,detail FROM events WHERE job=? AND kind='PREPARE_STEP_PROGRESS'
          AND json_extract(detail,'$.generation')=? ORDER BY id DESC LIMIT 1""",(job,generation)).fetchone()

    def inspect_progress(self,b,now):
        def inspect():
            r=self.latest_progress(b['job'],b['generation'])
            if not r or now-r['at']<180: return
            d=json.loads(r['detail'])
            if json.loads(b['items']).get(d['company'],{}).get('state')=='VERIFIED': return
            if self.db.execute("SELECT 1 FROM events WHERE job=? AND kind='PREPARE_STEP_STALLED' AND json_extract(detail,'$.progressId')=?",(b['job'],r['id'])).fetchone(): return
            current=self.m.job(b['job'])
            if current['state']!='RUNNING' or current['generation']!=b['generation']: return
            d.update(progressId=r['id'],elapsedSeconds=int(now-r['at']))
            self.m.event('controller','PREPARE_STEP_STALLED',b['job'],d)
            self.m.incident(b['job'],'PREPARE_STEP_STALLED:'+str(r['id']),'controller',json.dumps(d,ensure_ascii=False))
        self.m.transaction(inspect)

    def require_finished(self, job, generation):
        # A prepare stage must not bypass its company checks merely because
        # its predecessor used an unrecognised handoff format.
        b = self.db.execute('SELECT * FROM prepare_batches WHERE job=? AND generation=?',(job,generation)).fetchone()
        if not b:
            stage = self.db.execute('SELECT spec FROM workflow_stages WHERE job=?',(job,)).fetchone()
            if stage and json.loads(stage['spec']).get('kind') == 'prepare':
                raise ValueError('prepare batch missing: existing release-manifest.json enrollment required')
            return
        for company,item in json.loads(b['items']).items():
            if item['state'] == 'PENDING': raise ValueError('unfinished prepare company: '+company)
            for e in item['evidence']:
                if not Path(e['path']).is_file() or hashlib.sha256(Path(e['path']).read_bytes()).hexdigest()!=e['sha256']:
                    raise ValueError('stale prepare evidence: '+company)
            if item['state']=='VERIFIED':
                if hashlib.sha256(Path(b['manifest']).read_bytes()).hexdigest()!=b['manifest_hash']:
                    raise ValueError('stale prepare manifest')
                verify_platform_completion(b['manifest'],company,[e['path'] for e in item['evidence']])

    def tick(self, sessions=PEERS, run=subprocess.run, now=None, grace=60):
        now = time.time() if now is None else now
        sent = []
        self.adopt_registered()
        rows = self.db.execute("""SELECT b.*,j.owner,s.started FROM prepare_batches b
          JOIN jobs j ON j.id=b.job AND j.generation=b.generation
          JOIN workflow_stages s ON s.job=j.id WHERE j.state='RUNNING'""").fetchall()
        for b in rows:
            if self.m.closed(b['job']): continue
            if self.db.execute('SELECT 1 FROM workflow_results WHERE job=? AND generation=?',(b['job'],b['generation'])).fetchone(): continue
            self.inspect_progress(b,now)
            try: last = latest_turn(sessions[b['owner']])
            except (OSError,KeyError): continue
            if not last or last['state'] != 'task_complete' or last['at'] < (b['started'] or now) or now-last['at'] < grace: continue
            # Keep finish strict; a stale terminal item must not block other work.
            items = json.loads(b['items'])
            pending = [c for c,i in items.items() if i['state']=='PENDING']
            blocked = [c for c,i in items.items() if i['state']=='BLOCKED']
            if not pending:
                if blocked:
                    seen = self.db.execute("SELECT 1 FROM events WHERE job=? AND kind='PREPARE_BLOCKED_EXIT' AND json_extract(detail,'$.generation')=? AND json_extract(detail,'$.turn')=?",
                                           (b['job'],b['generation'],last['turn'])).fetchone()
                    if not seen:
                        self.m.event('controller','PREPARE_BLOCKED_EXIT',b['job'],
                                     {'generation':b['generation'],'turn':last['turn'],'blocked':blocked,
                                      'reason':'Ended without finish; blocked companies are not completed. No automatic redispatch.'})
                continue
            # Observe premature exit even while a recovery owner holds the lease.
            # This is not business completion and never changes company checkpoints.
            detail = {'generation':b['generation'], 'turn':last['turn'],
                      'pending':[c for c,i in items.items() if i['state']=='PENDING']}
            seen = self.db.execute("SELECT 1 FROM events WHERE job=? AND kind='PREPARE_EARLY_EXIT' AND json_extract(detail,'$.generation')=? AND json_extract(detail,'$.turn')=?",
                                   (b['job'],b['generation'],last['turn'])).fetchone()
            if not seen: self.m.event('controller','PREPARE_EARLY_EXIT',b['job'],detail)
            if self.db.execute("SELECT 1 FROM recovery_leases WHERE job=? AND generation=? AND state IN ('PENDING','LEASED','BLOCKED')",(b['job'],b['generation'])).fetchone(): continue
            # A checkpoint revision is progress, not a fresh retry budget.
            # At most one automatic continuation per generation. A distinct later
            # ended turn goes to the existing incident lane for diagnosis.
            prior = self.db.execute("SELECT * FROM prepare_resumes WHERE job=? AND generation=? ORDER BY created DESC LIMIT 1",
                                    (b['job'],b['generation'])).fetchone()
            if prior:
                if prior['state'] in ('DISPATCHED','NO_PROGRESS') and last['turn'] != prior['turn'] and last['at'] > prior['created']:
                    self.m.incident(b['job'],'PREPARE_EARLY_EXIT_REPEATED','controller',json.dumps(detail))
                continue
            stale_companies = [c for c,item in items.items() if any(
                not Path(e['path']).is_file() or hashlib.sha256(Path(e['path']).read_bytes()).hexdigest()!=e['sha256']
                for e in item['evidence'])]
            if not Path(b['manifest']).is_file() or hashlib.sha256(Path(b['manifest']).read_bytes()).hexdigest()!=b['manifest_hash']: continue
            try:
                self.check_registered_release(b['job'], b['manifest'], b['manifest_hash'])
            except ValueError as exc:
                self.m.incident(b['job'], 'PREPARE_RELEASE_MISMATCH', 'controller', str(exc))
                continue
            waiting=[]
            for company,item in json.loads(b['items']).items():
                if item['state']!='PENDING': continue
                readiness=environment(b['manifest'],company)
                if readiness and not readiness['ready']:waiting.append({'company':company,**readiness})
            if waiting:
                # Local probe only: no model wake while CDP/login is unavailable.
                # Tick rechecks readiness; unchanged failures do not append events.
                detail=json.dumps(waiting,ensure_ascii=False,sort_keys=True)
                prior=self.db.execute("SELECT detail FROM events WHERE job=? AND kind='PREPARE_ENVIRONMENT_WAIT' ORDER BY id DESC LIMIT 1",(b['job'],)).fetchone()
                if not prior or json.loads(prior[0])!=waiting:
                    self.m.event('controller','PREPARE_ENVIRONMENT_WAIT',b['job'],waiting)
                if len(waiting)==sum(i['state']=='PENDING' for i in json.loads(b['items']).values()): continue
            old = self.db.execute('SELECT * FROM prepare_resumes WHERE job=? AND generation=? AND revision=?',
                 (b['job'],b['generation'],b['revision'])).fetchone()
            if old:
                # No-progress retries are bounded: same revision never wakes twice.
                if old['state']=='DISPATCHED' and last['at']>old['created']:
                    self.db.execute("UPDATE prepare_resumes SET state='NO_PROGRESS' WHERE job=? AND generation=? AND revision=?",(b['job'],b['generation'],b['revision']))
                    self.m.event('controller','PREPARE_RESUME_NO_PROGRESS',b['job'],{'turn':last['turn'],'revision':b['revision']})
                continue
            # Unknown/sending/failed previous delivery must not be replayed after a checkpoint.
            if self.db.execute("SELECT 1 FROM prepare_resumes WHERE job=? AND generation=? AND state IN ('SENDING','DISPATCH_UNKNOWN','DISPATCH_FAILED')",(b['job'],b['generation'])).fetchone(): continue
            def reserve():
                j=self.m.job(b['job'])
                if self.m.closed(b['job']): return False
                if j['state']!='RUNNING' or j['generation']!=b['generation']: return False
                return self.db.execute('INSERT OR IGNORE INTO prepare_resumes VALUES(?,?,?,?,?,?,NULL)',
                  (b['job'],b['generation'],b['revision'],last['turn'],'SENDING',now)).rowcount == 1
            if not self.m.transaction(reserve): continue
            pending=[c for c,i in json.loads(b['items']).items() if i['state']=='PENDING']
            message=(f"Authorized prepare continuation from Manager: job={b['job']} generation={b['generation']}; "
                f"runtime={Path(__file__).parent}. Native task_complete was observed without workflow.finish. "
                "At execution time use batch_continuation.py current-release --job JOB. Use pendingCompanies for remaining execution; companies lists the full approved scope. "
                "The original authorization, job name and dispatch-time checkpoint snapshot are historical context. Never infer current targets or total count from them. "
                f"Remaining={pending}. Pending work: {json.dumps({c:items[c].get('fieldTask', 'approved scope') for c in pending}, ensure_ascii=False)}. "
                f"Stale company evidence requiring separate repair={stale_companies}. "
                "Read current user corrections and source bindings. Do not recreate saved resumes. A saved company's validator rejection or stale evidence is local to that company: continue other authorized PENDING companies before revisiting its proof. "
                "Respect user-directed homepage joint work separately; it must not delay independent platform input/save/reopen. No final application submission. "
                "Reuse verified submission history through its cutoff and check only the target's uncovered interval and current status. After a successful current connection and login check, continue input. "
                "Use batch_continuation.py checkpoint --actor terra --job JOB --file JSON with company,state VERIFIED or BLOCKED,paths (actual evidence files),reason. "
                "Report recoverable errors as commentary, then re-observe the current browser state and continue in the same turn. Do not end with a promise to continue. A company blocker does not stop other companies. Process remaining authorized companies, then workflow.py finish once with actual turn and output paths. "
                "Checkpoint is an evidence record, not independent approval. No peer fanout or periodic polling. If blocked record concrete evidence, never claim completion from delivery.")
            from platform_completion import SITE_ONLY
            message += ' ' + SITE_ONLY
            try:
                out=run([codex_executable(),'queue','--thread',THREADS[b['owner']],'--message',message],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=30,check=False)
                state='DISPATCHED' if out.returncode==0 else 'DISPATCH_FAILED'
                receipt={'returncode':out.returncode,'stdout':out.stdout[-1500:],'stderr':out.stderr[-1500:]}
            except Exception as exc: state,receipt='DISPATCH_UNKNOWN',{'error':str(exc)}
            self.db.execute('UPDATE prepare_resumes SET state=?,receipt=? WHERE job=? AND generation=? AND revision=?',
                (state,json.dumps(receipt),b['job'],b['generation'],b['revision']))
            if state == 'DISPATCHED':
                receipt['activation']=activate_queued_delivery(out,THREADS[b['owner']],run=run)
                self.db.execute('UPDATE prepare_resumes SET receipt=? WHERE job=? AND generation=? AND revision=?',
                    (json.dumps(receipt),b['job'],b['generation'],b['revision']))
            self.m.event('controller','PREPARE_RESUME_'+state,b['job'],{'revision':b['revision'],'endedTurn':last['turn'],'pending':pending,'receipt':receipt})
            sent.append({'job':b['job'],'state':state})
        return sent

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['checkpoint','status','current-release','progress']);p.add_argument('--db',default=str(DEFAULT_DB));p.add_argument('--actor');p.add_argument('--job');p.add_argument('--file');p.add_argument('--generation',type=int);p.add_argument('--company');p.add_argument('--step');p.add_argument('--last-success');p.add_argument('--evidence');a=p.parse_args()
    x=Continuation(Manager(a.db))
    if a.action=='checkpoint': x.checkpoint(a.actor,a.job,**json.loads(Path(a.file).read_text(encoding='utf-8-sig')))
    elif a.action=='progress': x.progress(a.actor,a.job,a.generation,a.company,a.step,a.last_success,a.evidence)
    elif a.action=='current-release':
        x.m.transaction(lambda: x.adopt_registered(a.job))
        row=x.db.execute("""SELECT b.job,b.generation,b.manifest,b.manifest_hash,b.items
                            FROM prepare_batches b JOIN jobs j ON j.id=b.job AND j.generation=b.generation
                            WHERE b.job=? AND j.state='RUNNING'""",(a.job,)).fetchone()
        if row is None: p.exit(1,'No active release for this job.\n')
        if hashlib.sha256(Path(row['manifest']).read_bytes()).hexdigest()!=row['manifest_hash']:
            p.exit(1,'Active release hash mismatch.\n')
        x.check_registered_release(a.job, row['manifest'], row['manifest_hash'])
        release=json.loads(Path(row['manifest']).read_text(encoding='utf-8-sig'))
        companies=[item['company'] if isinstance(item,dict) else item for item in release['companies']]
        result=dict(row)
        items=json.loads(result.pop('items'))
        if set(items)!=set(companies): p.exit(1,'Enrolled companies differ from approved scope.')
        print(json.dumps(dict(result,companies=companies,companyCount=len(companies),
                              pendingCompanies=[c for c in companies if items[c]['state']=='PENDING'],
                              fieldTasks={c:i['fieldTask'] for c,i in items.items() if i.get('fieldTask')},
                              companyStates={c:items[c]['state'] for c in companies})))
    else:
        batches = [dict(r) for r in x.db.execute('SELECT * FROM prepare_batches WHERE job=? ORDER BY generation',(a.job,))]
        for batch in batches:
            row = x.db.execute("SELECT detail FROM events WHERE job=? AND kind='CENTRAL_SAVED_COMPARISON' AND json_extract(detail,'$.sourceGeneration')=? ORDER BY id DESC LIMIT 1",
                               (a.job,batch['generation'])).fetchone()
            if row:
                batch['centralComparison'] = json.loads(row[0])
        print(json.dumps(batches,ensure_ascii=True))
