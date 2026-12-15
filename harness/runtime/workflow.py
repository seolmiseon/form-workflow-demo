"""Explicit authorized plans -> monitored jobs -> independently checked successors.

Local trusted actors, not an authorization boundary. No final submission stage.
Messages are notifications; neither delivery nor claim is completion.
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
from outbox_adapter import THREADS


class Workflow:
    def archive_standby(self, actor, evidence_file):
        """User-requested retirement of enumerated historical plans, not completion."""
        self.m.peer(actor)
        p=Path(evidence_file).resolve(); data=json.loads(p.read_text(encoding='utf-8-sig'))
        if data.get('confirmedBy')!='user' or not data.get('userStatement') or not data.get('sourceThread'):
            raise ValueError('explicit user archive evidence required')
        plans=data.get('plans',[]); keep=data.get('preservePlans',[])
        if not plans or set(plans)&set(keep): raise ValueError('explicit disjoint archive scope required')
        self.db.execute('CREATE TABLE IF NOT EXISTS workflow_retirements(plan TEXT PRIMARY KEY,evidence TEXT NOT NULL,sha256 TEXT NOT NULL)')
        def run():
            for plan in plans:
                if not self.db.execute('SELECT 1 FROM workflow_plans WHERE id=?',(plan,)).fetchone():raise ValueError('unknown plan')
                if self.db.execute("SELECT 1 FROM workflow_stages s JOIN jobs j ON j.id=s.job WHERE s.plan=? AND j.state='RUNNING'",(plan,)).fetchone():raise ValueError('active worker must stop before archival')
            for plan in plans:
                self.db.execute('INSERT OR IGNORE INTO workflow_retirements VALUES(?,?,?)',(plan,str(p),hashlib.sha256(p.read_bytes()).hexdigest()))
                for row in self.db.execute('SELECT job FROM workflow_stages WHERE plan=?',(plan,)).fetchall():
                    self.m.retire_requests(row['job'])
                    self.m.event(actor,'HISTORICAL_AUTOMATION_RETIRED',row['job'],{'plan':plan,'evidence':str(p),'notCompletion':True,'notSubmission':True})
            return {'retiredPlans':plans,'preservedPlans':keep,'completionClaimed':False}
        return self.m.transaction(run)

    def __init__(self, manager):
        self.m, self.db = manager, manager.db
        manager.peer_reviews()
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS workflow_plans(id TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workflow_stages(
          job TEXT PRIMARY KEY, plan TEXT NOT NULL, ordinal INTEGER NOT NULL,
          spec TEXT NOT NULL, work TEXT, version TEXT, files TEXT, started REAL,
          UNIQUE(plan,ordinal));
        CREATE TABLE IF NOT EXISTS workflow_delivery(
          job TEXT NOT NULL, generation INTEGER NOT NULL, recipient TEXT NOT NULL,
          purpose TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT,
          PRIMARY KEY(job,generation,recipient,purpose));
        CREATE TABLE IF NOT EXISTS workflow_results(
          job TEXT NOT NULL,generation INTEGER NOT NULL,actor TEXT NOT NULL,
          turn TEXT NOT NULL,files TEXT NOT NULL,PRIMARY KEY(job,generation));
        ''')
        self.db.executescript('''
        CREATE TRIGGER IF NOT EXISTS closed_workflow_fence
        BEFORE UPDATE OF state,generation ON jobs
        WHEN (NEW.state<>OLD.state OR NEW.generation<>OLD.generation) AND EXISTS(
          SELECT 1 FROM workflow_stages s JOIN workflow_stages t ON t.plan=s.plan
          JOIN jobs terminal ON terminal.id=t.job
          WHERE s.job=OLD.id AND terminal.state='CANCELLED'
          AND t.ordinal=(SELECT MAX(ordinal) FROM workflow_stages WHERE plan=s.plan))
        BEGIN SELECT RAISE(ABORT,'closed workflow immutable; use explicit new work'); END;
        ''')

    def register(self, plan):
        if not plan.get('authorization') or plan.get('finalSubmit') is not False:
            raise ValueError('explicit authorization and finalSubmit=false required')
        stages = plan.get('stages', [])
        if not stages or len({s['id'] for s in stages}) != len(stages):
            raise ValueError('unique nonempty stages required')
        for s in stages:
            self.m.peer(s['owner'])
            if s['kind'] not in ('analysis', 'draft', 'final-review', 'prepare') or not s.get('task'):
                raise ValueError('supported task required; submission forbidden')
            if not 1 <= s.get('timeoutSeconds', 1800) <= 86400:
                raise ValueError('invalid timeout')
        if plan.get('executionContext'):
            raise ValueError('session separation withdrawn; use existing actor threads')
        raw = json.dumps(plan, ensure_ascii=False, sort_keys=True)
        def run():
            old = self.db.execute('SELECT body FROM workflow_plans WHERE id=?', (plan['id'],)).fetchone()
            if old and old['body'] != raw:
                raise ValueError('plan immutable; new version required')
            self.db.execute('INSERT OR IGNORE INTO workflow_plans VALUES(?,?)', (plan['id'], raw))
            previous = None
            for n, s in enumerate(stages):
                ident = plan['id'] + ':' + s['id']
                if not old and self.db.execute('SELECT 1 FROM jobs WHERE id=?',(ident,)).fetchone():
                    raise ValueError('job id already owned outside this plan')
                self.db.execute('INSERT OR IGNORE INTO workflow_stages(job,plan,ordinal,spec) VALUES(?,?,?,?)',
                                (ident, plan['id'], n, json.dumps(s, ensure_ascii=False)))
                self.db.execute('INSERT OR IGNORE INTO jobs(id,owner,state,resource,dependency,deadline) VALUES(?,?,?,?,?,?)',
                                (ident, s['owner'], 'WAITING' if previous else 'READY',
                                 s.get('resource', ident), previous, time.time()+s.get('timeoutSeconds',1800)))
                previous = ident
        self.m.transaction(run)
        self.reconcile()

    def extend_discovery(self, actor, job, request):
        """Append independent comparison inside an explicitly authorized active plan."""
        from workflow_entry import validate_plan
        if actor != 'central' or not request.get('authorization'):
            raise ValueError('explicit central migration authorization required')
        def run():
            j = self.m.job(job)
            row = self.db.execute('SELECT p.* FROM workflow_plans p JOIN workflow_stages s ON s.plan=p.id WHERE s.job=?', (job,)).fetchone()
            if not row: raise ValueError('registered discovery required')
            old = json.loads(row['body'])
            if old.get('scope') != 'discovery-only' or self.m.closed(job):
                raise ValueError('active discovery only')
            if j['generation'] != request.get('generation'): raise ValueError('stale generation')
            additions = request.get('stages', [])
            if old.get('independentComparison'):
                if old['stages'][1:] == additions: return {'state': 'ALREADY_EXTENDED'}
                raise ValueError('different migration already registered')
            if j['state'] != 'RUNNING' or len(old['stages']) != 1:
                raise ValueError('single running discovery required')
            if hashlib.sha256(row['body'].encode()).hexdigest() != request.get('expectedPlanSha256'):
                raise ValueError('stale plan binding')
            new = {**old, 'independentComparison': True, 'stages': old['stages'] + additions}
            validate_plan(new)
            previous = job
            for ordinal, spec in enumerate(additions, 1):
                ident = row['id'] + ':' + spec['id']
                self.db.execute('INSERT INTO workflow_stages(job,plan,ordinal,spec) VALUES(?,?,?,?)',
                    (ident, row['id'], ordinal, json.dumps(spec, ensure_ascii=False)))
                self.db.execute("INSERT INTO jobs(id,owner,state,resource,dependency,deadline) VALUES(?,?,'WAITING',?,?,?)",
                    (ident, spec['owner'], ident, previous, time.time()+spec.get('timeoutSeconds',1800)))
                previous = ident
            self.db.execute('UPDATE workflow_plans SET body=? WHERE id=?', (json.dumps(new, ensure_ascii=False, sort_keys=True), row['id']))
            self.m.event(actor, 'DISCOVERY_COMPARISON_APPENDED', job,
                {'authorization': request['authorization'], 'before': old, 'after': new})
            return {'state': 'EXTENDED', 'plan': row['id'], 'addedStages': len(additions)}
        return self.m.transaction(run)

    def notice(self, row, recipient, purpose):
        if self.m.closed(row['id']):
            self.m.retire_requests(row['id'])
            return
        if purpose == 'repair' and self.db.execute(
            "SELECT 1 FROM workflow_delivery WHERE job=? AND generation=? AND purpose='repair' AND state!='CANCELLED'",
            (row['id'], row['generation']),
        ).fetchone():
            return
        self.db.execute('INSERT OR IGNORE INTO workflow_delivery VALUES(?,?,?,?,\'PENDING\',NULL)',
                        (row['id'], row['generation'], recipient, purpose))

    def role_chain(self, job):
        row=self.db.execute('SELECT p.body FROM workflow_plans p JOIN workflow_stages s ON s.plan=p.id WHERE s.job=?',(job,)).fetchone()
        return bool(row and json.loads(row['body']).get('reviewPolicy')=='role-chain')

    def close_submitted(self, actor, job, evidence_file):
        """Trusted operator records explicit user submission; never fabricate prepare PASS.

        Scoped to a terminal prepare job and exact generation. Cancels outstanding
        automation, preserving result files and historic receipts for audit.
        """
        self.m.peer(actor)
        path=Path(evidence_file).resolve()
        evidence=json.loads(path.read_text(encoding='utf-8-sig'))
        if evidence.get('job')!=job or evidence.get('confirmedBy')!='user' or evidence.get('submitted') is not True:
            raise ValueError('explicit user submission for exact job required')
        for key in ('company','resumeId','userStatement','sourceThread','confirmedAt'):
            if not isinstance(evidence.get(key),str) or not evidence[key].strip():
                raise ValueError('submission evidence missing '+key)
        detail={'evidence':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                'confirmation':evidence,'automationVerified':False}
        def run():
            row=self.m.job(job)
            stage=self.db.execute('SELECT spec FROM workflow_stages WHERE job=?',(job,)).fetchone()
            if not stage or json.loads(stage['spec'])['kind']!='prepare':
                raise ValueError('only prepare may be closed by user submission')
            if row['generation']!=evidence.get('generation'):
                raise ValueError('stale submission generation')
            if self.db.execute('SELECT 1 FROM jobs WHERE dependency=?',(job,)).fetchone():
                raise ValueError('submission cannot release dependent work')
            prior=self.db.execute("SELECT 1 FROM events WHERE job=? AND kind='USER_SUBMISSION_RECONCILED'",(job,)).fetchone()
            if row['state']=='CANCELLED':
                if not prior: raise ValueError('already cancelled for another reason')
                self.retire_closed_plans()
                return {'job':job,'state':'CANCELLED','alreadyRecorded':True}
            self.db.execute("UPDATE jobs SET state='CANCELLED' WHERE id=?",(job,))
            self.db.execute("UPDATE workflow_delivery SET state='CANCELLED' WHERE job=? AND state IN ('PENDING','DISPATCH_FAILED','DISPATCH_UNKNOWN')",(job,))
            self.db.execute("UPDATE outbox SET state='CANCELLED' WHERE incident IN (SELECT id FROM incidents WHERE job=?)",(job,))
            self.db.execute("UPDATE recovery_leases SET state='CANCELLED' WHERE job=?",(job,))
            self.db.execute("UPDATE incidents SET state='CLOSED' WHERE job=?",(job,))
            self.m.event(actor,'USER_SUBMISSION_RECONCILED',job,detail)
            self.retire_closed_plans()
            return {'job':job,'state':'CANCELLED','reason':'user submitted; residual automation retired','automationVerified':False}
        return self.m.transaction(run)

    def retire_closed_plans(self):
        for s in self.db.execute('SELECT job FROM workflow_stages').fetchall():
            if self.m.closed(s['job']):
                self.m.retire_requests(s['job'])

    @staticmethod
    def bound_file_current(f):
        p=Path(f['path'])
        if not p.is_file(): return False
        raw=p.read_bytes()
        if hashlib.sha256(raw).hexdigest()==f['sha256']: return True
        # A shared experience ledger is append-only. Unrelated additions do not
        # alter the bound evidence. Corrections of old records still need review.
        if p.name!='experience-ledger.jsonl': return False
        lines=raw.splitlines(keepends=True); prefix=b''
        for n,line in enumerate(lines):
            prefix+=line
            if hashlib.sha256(prefix).hexdigest()!=f['sha256']: continue
            try:
                old={json.loads(x)['id'] for x in lines[:n+1] if x.strip()}
                added=[json.loads(x) for x in lines[n+1:] if x.strip()]
                return all(x.get('id') not in old and x.get('supersedes') not in old for x in added)
            except (ValueError,KeyError,TypeError): return False
        return False

    def internal_prepare_blocker(self, job, generation):
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='prepare_batches'").fetchone():
            return None
        row = self.db.execute('SELECT items FROM prepare_batches WHERE job=? AND generation=?', (job, generation)).fetchone()
        if not row:
            return None
        for company, item in json.loads(row['items']).items():
            if item.get('state') != 'BLOCKED':
                continue
            reason = item.get('reason', '')
            # Unknown blockers are internal until an actionable user dependency
            # is established. Final submission waits require VERIFIED items.
            # New classifications must not retroactively reopen legacy waits.
            classified = item.get('blockerClassificationVersion') == 2
            internal_codes = ('LOOP_REVIEW_REQUIRED', 'WORKER_FAILED', 'NODE_PATH', 'missing Playwright module', 'browser-execution anomaly', 'invalid application argument')
            legacy_internal = any(code in reason for code in internal_codes)
            user_wait = reason.strip() in ('LOGIN_REQUIRED', 'MFA_REQUIRED')
            for artifact in item.get('evidence', []):
                p = Path(artifact['path'])
                if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != artifact['sha256']:
                    continue
                if p.suffix == '.json':
                    try:
                        evidence = json.loads(p.read_text(encoding='utf-8-sig'))
                        blocker = evidence.get('blocker', {})
                        if (blocker.get('owner') == 'user'
                            and blocker.get('code') in ('LOGIN_REQUIRED', 'MFA_REQUIRED', 'USER_DECISION_REQUIRED', 'USER_INPUT_REQUIRED')
                            and isinstance(blocker.get('requiredAction'), str)
                            and blocker['requiredAction'].strip()
                            and blocker.get('company') == company):
                            user_wait = True
                    except (ValueError, AttributeError):
                        continue
            if not user_wait and (classified or legacy_internal):
                return {'company': company, 'reason': reason, 'generation': generation,
                        'classification': 'INTERNAL_REPAIR_REQUIRED'}
        return None

    def return_mismatched_prepare(self, job):
        """Inside reconcile's transaction, return a stale enrolled release to its producer."""
        if not job['dependency'] or not self.role_chain(job['id']):
            return False
        parent = self.m.job(job['dependency'])
        if parent['state'] != 'HANDED_OFF' or self.m.closed(job['id']):
            return False
        if self.db.execute('SELECT 1 FROM user_execution_holds WHERE job IN (?,?)', (job['id'], parent['id'])).fetchone():
            return False
        batch = self.db.execute('SELECT manifest,manifest_hash,items FROM prepare_batches WHERE job=? AND generation=?', (job['id'], job['generation'])).fetchone()
        if not batch:
            return False
        stage = self.db.execute('SELECT files FROM workflow_stages WHERE job=?', (parent['id'],)).fetchone()
        releases = [f for f in json.loads(stage['files'] or '[]') if Path(f['path']).name == 'release-manifest.json']
        if len(releases) != 1:
            return False
        ref = releases[0]
        reason = {'reviewJob': job['id'], 'registered': ref, 'enrolled': {'manifest':batch['manifest'],'manifest_hash':batch['manifest_hash']}}
        if Path(ref['path']).resolve() == Path(batch['manifest']).resolve() and ref['sha256'] == batch['manifest_hash']:
            if job['state']=='RUNNING':
                return False
            missing = []
            for company, item in json.loads(batch['items']).items():
                if item.get('state') != 'BLOCKED':
                    continue
                for artifact in item.get('evidence', []):
                    path = Path(artifact['path'])
                    if path.suffix != '.json' or not path.is_file():
                        continue
                    raw = path.read_bytes()
                    if hashlib.sha256(raw).hexdigest() != artifact['sha256']:
                        continue
                    try:
                        report = json.loads(raw)
                    except (ValueError, UnicodeError):
                        continue
                    if not isinstance(report, dict) or report.get('job') != job['id']:
                        continue
                    if report.get('workflowGeneration') != job['generation'] or report.get('releaseManifest') != ref:
                        continue
                    if any(isinstance(row, dict) and row.get('company') == company and row.get('currentResumeBindings') == []
                           for row in report.get('companies', []) if isinstance(report.get('companies'), list)):
                        missing.append(company)
                        break
            if missing:
                reason.update(companies=missing, reason='Existing resume binding missing from the approved inputs. Repair the release before dispatching prepare.')
            else:
                prior = self.db.execute('SELECT items FROM prepare_batches WHERE job=? AND generation=? AND manifest_hash=?',
                                        (job['id'],job['generation']-1,ref['sha256'])).fetchone()
                if not prior:
                    return False
                previous = json.loads(prior['items'])
                for company,item in json.loads(batch['items']).items():
                    old = previous.get(company,{})
                    if item.get('state')!='BLOCKED' or old.get('state')!='BLOCKED':
                        continue
                    for artifact in item.get('evidence',[]):
                        path = Path(artifact['path'])
                        if path.suffix!='.json' or not path.is_file():
                            continue
                        raw = path.read_bytes()
                        if hashlib.sha256(raw).hexdigest()!=artifact['sha256']:
                            continue
                        try:
                            evidence = json.loads(raw)
                        except (ValueError,UnicodeError):
                            continue
                        if (isinstance(evidence,dict) and evidence.get('job')==job['id'] and evidence.get('generation')==job['generation']
                            and evidence.get('company')==company and evidence.get('draftChanged') is False
                            and evidence.get('priorSavedEvidence') in old.get('evidence',[])):
                            reason.update(company=company, reason='Repeated unchanged saved evidence under the same release. Central review must reconcile the saved result and verifier before another prepare assignment.')
                            break
                    if 'reason' in reason:
                        break
                if 'reason' not in reason:
                    return False
        else:
            reason['reason']='Enrolled release differs from final approval. Rebind current user-approved inputs and save checks, preserve prior saved records and user holds, verify release and finish for normal prepare dispatch.'
        self.db.execute("UPDATE jobs SET state='PAUSED',deadline=? WHERE id=?", (time.time()+1800,parent['id']))
        self.m.event('workflow','WORKFLOW_REVIEW_REJECTED',parent['id'],reason)
        self.db.execute("UPDATE jobs SET state='WAITING',generation=generation+1 WHERE id=?", (job['id'],))
        self.notice(parent,parent['owner'],'repair')
        self.db.execute("UPDATE workflow_stages SET work=NULL,version=NULL,files=NULL,started=NULL WHERE job=?", (job['id'],))
        self.m.event('workflow','WORKFLOW_DEPENDENCY_INVALIDATED',job['id'],reason)
        return True

    def check_review_handoff(self, prepare, spec):
        """An explicitly approved writing scope is waiting on its review owner."""
        parent = self.m.job(prepare['dependency'])
        if parent['state'] != 'RUNNING' or self.m.closed(parent['id']):
            return
        signal = self.db.execute(
            "SELECT at,detail FROM events WHERE job=? AND kind='USER_SCOPE_UPDATED' ORDER BY id DESC LIMIT 1",
            (prepare['id'],)).fetchone()
        if not signal or time.time() - signal['at'] < 180:
            return
        detail = json.loads(signal['detail'])
        digest = detail.get('sha256')
        if not digest or digest not in spec.get('task', ''):
            return
        try:
            approval = Path(detail['authorization']).read_bytes()
            if hashlib.sha256(approval).hexdigest() != digest or 'save' not in json.loads(approval).get('approvedActions', []):
                return
        except (KeyError, OSError, ValueError):
            return
        # A recorded finish can legitimately wait on the collector's turn evidence.
        if self.db.execute("SELECT 1 FROM workflow_results WHERE job=? AND generation=?",
                           (parent['id'], parent['generation'])).fetchone():
            return
        self.m.incident(parent['id'], 'APPROVED_HANDOFF_MISSING', 'workflow',
                        'Approved writing scope waits for the review owner to register the release.')

    def reconcile(self):
        self.m.retire_obsolete_recoveries()
        self.retire_closed_plans()
        # Reopen the changed producer, not a successor that cannot repair it.
        for s in self.db.execute("SELECT s.* FROM workflow_stages s JOIN jobs j ON j.id=s.job WHERE j.state IN ('VERIFIED','HANDED_OFF','AWAITING_USER')").fetchall():
            if self.m.closed(s['job']) or self.m.job(s['job'])['state']=='AWAITING_USER': continue
            files=json.loads(s['files'] or '[]')
            if any(not self.bound_file_current(f) for f in files):
                self.db.execute("UPDATE jobs SET state='PAUSED',deadline=? WHERE id=?",(time.time()+1800,s['job']))
                self.m.event('workflow','WORKFLOW_SOURCE_STALE',s['job'],{'reason':'verified producer changed; producer must rework and obtain new reviews'})
        # Propagate invalid dependencies before inspecting submitted child output.
        for s in self.db.execute('SELECT job FROM workflow_stages ORDER BY plan,ordinal').fetchall():
            j=self.m.job(s['job'])
            if self.m.closed(j['id']) or j['state']=='AWAITING_USER': continue
            if j['dependency'] and j['state'] in ('WAITING','READY','RUNNING','REVIEW'):
                parent=self.db.execute('SELECT files FROM workflow_stages WHERE job=?',(j['dependency'],)).fetchone()
                if self.m.job(j['dependency'])['state']=='VERIFIED' and parent and any(not self.bound_file_current(f) for f in json.loads(parent['files'] or '[]')):
                    self.db.execute("UPDATE jobs SET state='BLOCKED' WHERE id=?",(j['id'],))
                    self.m.event('workflow','CLOSED_SOURCE_CONSUMER_BLOCKED',j['id'],{'dependency':j['dependency'],'reason':'closed result preserved; explicit corrected version required'})
                    continue
            if j['dependency'] and self.m.job(j['dependency'])['state'] not in ('VERIFIED','HANDED_OFF'):
                if j['state']=='READY': self.db.execute("UPDATE jobs SET state='WAITING' WHERE id=?",(j['id'],))
                elif j['state'] in ('RUNNING','REVIEW','VERIFIED','HANDED_OFF','AWAITING_USER'):
                    self.db.execute("UPDATE jobs SET state='PAUSED' WHERE id=?",(j['id'],))
                    self.m.event('workflow','WORKFLOW_DEPENDENCY_INVALIDATED',j['id'],{'dependency':j['dependency']})
        # Worker can finish within its execution turn. Binding waits for the
        # collector's actual task_complete observation, not another model wakeup.
        for intent in self.db.execute("SELECT r.* FROM workflow_results r JOIN jobs j ON j.id=r.job AND j.generation=r.generation WHERE j.state='RUNNING'").fetchall():
            if self.m.closed(intent['job']): continue
            work=self.db.execute('SELECT id,version FROM work WHERE actor=? AND turn=?',(intent['actor'],intent['turn'])).fetchall()
            files=json.loads(intent['files'])
            if any(not Path(f['path']).is_file() or hashlib.sha256(Path(f['path']).read_bytes()).hexdigest()!=f['sha256'] for f in files):
                self.db.execute("UPDATE jobs SET state='PAUSED' WHERE id=?",(intent['job'],))
                self.m.event('workflow','WORKFLOW_REVISE',intent['job'],{'reason':'result changed before observation'})
            elif len(work)==1:
                try:
                    self.result(intent['actor'],intent['job'],work[0]['id'],work[0]['version'],[f['path'] for f in files],reconcile=False)
                except (ValueError,OSError) as exc:
                    # A malformed/legacy result intent must not stop all other plans.
                    self.db.execute("UPDATE jobs SET state='PAUSED' WHERE id=?",(intent['job'],))
                    self.m.event('workflow','WORKFLOW_BINDING_REJECTED',intent['job'],{'reason':str(exc)})
        def run():
            for s in self.db.execute('SELECT * FROM workflow_stages ORDER BY plan,ordinal').fetchall():
                j = self.m.job(s['job']); spec = json.loads(s['spec'])
                if self.m.closed(j['id']): continue
                if spec.get('kind') == 'prepare' and j['state'] == 'WAITING' and j['dependency']:
                    self.check_review_handoff(j, spec)
                if spec.get('kind') == 'prepare' and j['state'] in ('PAUSED', 'RUNNING','REVIEW','AWAITING_USER') and self.return_mismatched_prepare(j):
                    continue
                if spec.get('kind') == 'prepare' and j['state'] in ('REVIEW', 'AWAITING_USER'):
                    blocker = self.internal_prepare_blocker(j['id'], j['generation'])
                    if blocker:
                        self.db.execute("UPDATE jobs SET state='PAUSED',deadline=? WHERE id=?", (time.time()+1800,j['id']))
                        self.m.event('workflow','PREPARE_INTERNAL_REPAIR_REQUIRED',j['id'],blocker)
                        self.notice(j,j['owner'],'repair')
                        continue
                # Dependency invalidation is not a worker-owned failure. Once
                # the repaired producer is accepted, schedule fresh execution
                # rather than leaving the consumer behind a spent repair notice.
                if j['state']=='PAUSED' and j['dependency'] and self.m.job(j['dependency'])['state'] in ('VERIFIED','HANDED_OFF'):
                    cause=self.db.execute("SELECT kind FROM events WHERE job=? AND kind IN ('WORKFLOW_DEPENDENCY_INVALIDATED','WORKFLOW_SOURCE_STALE','WORKFLOW_REVISE','WORKFLOW_BINDING_REJECTED','WORKFLOW_REVIEW_REJECTED','PREPARE_INTERNAL_REPAIR_REQUIRED','WORKFLOW_DEPENDENCY_RESUMED') ORDER BY id DESC LIMIT 1",(j['id'],)).fetchone()
                    if cause and cause['kind']=='WORKFLOW_DEPENDENCY_INVALIDATED':
                        old_generation=j['generation']
                        self.db.execute("UPDATE jobs SET state='WAITING',generation=generation+1 WHERE id=?",(j['id'],))
                        self.db.execute('UPDATE workflow_stages SET work=NULL,version=NULL,files=NULL,started=NULL WHERE job=?',(j['id'],))
                        self.db.execute("UPDATE workflow_delivery SET state='CANCELLED' WHERE job=? AND generation=? AND state IN ('PENDING','DISPATCHED')",(j['id'],old_generation))
                        self.m.event('workflow','WORKFLOW_DEPENDENCY_RESUMED',j['id'],{'dependency':j['dependency'],'previousGeneration':old_generation,'generation':old_generation+1})
                        j=self.m.job(j['id'])
                if j['state'] == 'WAITING' and self.m.job(j['dependency'])['state'] in ('VERIFIED','HANDED_OFF'):
                    self.db.execute("UPDATE jobs SET state='READY',deadline=? WHERE id=?",
                                    (time.time()+spec.get('timeoutSeconds',1800), j['id']))
                    j = self.m.job(j['id'])
                if j['state'] == 'REVIEW':
                    w = self.db.execute('SELECT * FROM work WHERE id=? AND version=?', (s['work'],s['version'])).fetchone()
                    files = json.loads(s['files'])
                    stale = any(not Path(f['path']).is_file() or hashlib.sha256(Path(f['path']).read_bytes()).hexdigest()!=f['sha256'] for f in files)
                    if self.role_chain(j['id']) and w and not stale:
                        # The NEXT named stage performs the review. Do not invoke
                        # two additional reviewers and then repeat the same review.
                        next_stage=self.db.execute('SELECT 1 FROM jobs WHERE dependency=?',(j['id'],)).fetchone()
                        state='HANDED_OFF' if next_stage else 'AWAITING_USER'
                        self.db.execute('UPDATE jobs SET state=? WHERE id=?',(state,j['id']))
                        self.db.execute("UPDATE reviews SET state='SKIPPED_ROLE_CHAIN' WHERE work=? AND state='PENDING'",(s['work'],))
                        self.m.event('workflow',state,j['id'],{'work':s['work'],'notSemanticApproval':True})
                        continue
                    rejected = self.db.execute("SELECT 1 FROM reviews WHERE work=? AND verdict IN ('REVISE','BLOCKED')",(s['work'],)).fetchone()
                    if stale or not w or rejected or w['state'] in ('REWORK','REVIEW_CONFLICT'):
                        self.db.execute("UPDATE jobs SET state='PAUSED' WHERE id=?", (j['id'],))
                        self.m.event('workflow','WORKFLOW_REVISE',j['id'],{'reason':'stale result or independent rejection; owner repair required'})
                        self.notice(j,j['owner'],'repair')
                        continue
                    reviews = self.db.execute("SELECT * FROM reviews WHERE work=? AND verdict='PASS'", (s['work'],)).fetchall()
                    if w['state']=='PEER_REVIEW_ACCEPTED' and len(reviews)==2 and all(
                        r['reviewer']!=j['owner'] and all(f['path'] in json.loads(r['evidence']).get('checked',[]) for f in files) for r in reviews):
                        self.db.execute("UPDATE jobs SET state='VERIFIED' WHERE id=?", (j['id'],))
                        self.m.event('workflow','STAGE_VERIFIED',j['id'],{'work':s['work'],'version':s['version']})
                    else:
                        for peer in THREADS:
                            if peer != j['owner']: self.notice(j, peer, 'review')
                elif j['state']=='READY':
                    self.notice(j, j['owner'], 'execute')
                elif j['state']=='PAUSED':
                    self.notice(j,j['owner'],'repair')
                    if j['deadline'] < time.time():
                        self.m.incident(j['id'],'WORKFLOW_REPAIR_STALLED','monitor','owner repair deadline exceeded; investigate, do not write concurrently')
        self.m.transaction(run)

    def request_revision(self, actor, job, reason, release_path=None):
        """The running next-stage reviewer returns the direct producer for repair."""
        def run():
            reviewer = self.m.job(job)
            self.m.require_open(job)
            if not reason.strip():
                raise ValueError('concrete revision reason required')
            parent_id = reviewer['dependency']
            if not parent_id or not self.role_chain(job):
                raise ValueError('role-chain predecessor required')
            parent = self.m.job(parent_id)
            self.m.require_open(parent_id)
            stage = self.db.execute('SELECT spec FROM workflow_stages WHERE job=?',(job,)).fetchone()
            prepare = json.loads(stage['spec'])['kind']=='prepare'
            recall = (prepare and reviewer['state']=='PAUSED' and actor=='central'
                      and parent['owner']==actor and reviewer['owner']!=actor)
            if not recall and (reviewer['owner']!=actor or reviewer['state']!='RUNNING' or parent['owner']==actor):
                raise ValueError('running reviewer or paused preparation release owner required')
            if parent['state']!='HANDED_OFF':
                raise ValueError('handed-off producer required')
            if prepare:
                files = self.db.execute('SELECT files FROM workflow_stages WHERE job=?',(parent_id,)).fetchone()
                releases = [f for f in json.loads(files['files'] or '[]') if Path(f['path']).name=='release-manifest.json']
                if recall and not releases:
                    raise ValueError('registered release required for recall')
                if releases:
                    if len(releases)!=1 or not release_path or Path(release_path).resolve()!=Path(releases[0]['path']).resolve():
                        raise ValueError('Use --file with the current predecessor release-manifest.json; stale rejection ignored')
                    if hashlib.sha256(Path(release_path).read_bytes()).hexdigest()!=releases[0]['sha256']:
                        raise ValueError('Release file changed; report stale-file evidence to central')
            self.db.execute("UPDATE jobs SET state='PAUSED',deadline=? WHERE id=?", (time.time()+1800,parent_id))
            self.m.event(actor,'WORKFLOW_REVIEW_REJECTED',parent_id,{'reviewJob':job,'reason':reason})
            self.notice(parent,parent['owner'],'repair')
            # Invalidate this review and every dependent stage, including old intents.
            todo=[job]
            while todo:
                child=todo.pop()
                if self.m.closed(child) or self.m.job(child)['state'] in ('VERIFIED','AWAITING_USER'): continue
                todo.extend(row['id'] for row in self.db.execute('SELECT id FROM jobs WHERE dependency=?',(child,)))
                if recall:
                    self.db.execute("UPDATE workflow_delivery SET state='CANCELLED' WHERE job=? AND generation=? AND state IN ('PENDING','DISPATCHED','DISPATCH_FAILED','DISPATCH_UNKNOWN')",
                                    (child,self.m.job(child)['generation']))
                self.db.execute("UPDATE jobs SET state='WAITING',generation=generation+1 WHERE id=?",(child,))
                self.db.execute('UPDATE workflow_stages SET work=NULL,version=NULL,files=NULL,started=NULL WHERE job=?',(child,))
        self.m.transaction(run)

    def claim(self, actor, job):
        self.reconcile()
        row = self.m.job(job)
        if row['owner']==actor and row['state']=='RUNNING': return dict(row)
        result = self.m.apply({'actor':actor,'action':'claim','job':job,'generation':row['generation']})
        self.db.execute('UPDATE workflow_stages SET started=? WHERE job=?',(time.time(),job))
        return result

    def finish(self, actor, job, turn, paths):
        from batch_continuation import Continuation
        continuation = Continuation(self.m)
        def run():
            j=self.m.job(job)
            self.m.require_open(job)
            if j['owner']!=actor or j['state']!='RUNNING' or not turn or not paths:
                raise ValueError('running owner, actual turn and output paths required')
            if turn.startswith(('exec-','call_','call-')):
                raise ValueError('tool call ID is not an execution turn ID')
            if turn in THREADS.values():
                raise ValueError('chat ID is not an execution turn ID')
            stage=self.db.execute('SELECT spec FROM workflow_stages WHERE job=?',(job,)).fetchone()
            spec=json.loads(stage['spec']) if stage else {}
            if spec.get('kind')=='draft':
                # Explicit legacy task wording remains supported without rewriting
                # immutable plans. New callers can use the structured flag.
                required=spec.get('draftReviewRequired') is True or 'jointRecommendation' in spec.get('task','')
                __import__('platform_completion').verify_draft(paths,required=required)
            if stage and json.loads(stage['spec']).get('kind')=='final-review':
                __import__('platform_completion').verify_release(paths, job=job, generation=j['generation'], turn=turn, stage=spec)
            continuation.require_finished(job, j['generation'])
            collision=self.db.execute('SELECT job FROM workflow_results WHERE actor=? AND turn=? AND (job<>? OR generation<>?)',(actor,turn,job,j['generation'])).fetchone()
            if collision: raise ValueError('one execution turn per stage; use one batch stage for multiple company outputs')
            files=[]
            for path in paths:
                p=Path(path).resolve(strict=True)
                files.append({'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()})
            raw=json.dumps(files)
            old=self.db.execute('SELECT * FROM workflow_results WHERE job=? AND generation=?',(job,j['generation'])).fetchone()
            if old and (old['turn']!=turn or old['files']!=raw): raise ValueError('finish intent immutable')
            self.db.execute('INSERT OR IGNORE INTO workflow_results VALUES(?,?,?,?,?)',(job,j['generation'],actor,turn,raw))
        try:
            self.m.transaction(run)
        except Exception as exc:
            def record_failure():
                current=self.m.job(job)
                stage=self.db.execute('SELECT spec FROM workflow_stages WHERE job=?',(job,)).fetchone()
                self.m.event(actor,'WORKFLOW_FINISH_REJECTED',job,{
                    'generation':current['generation'],'turn':turn,'paths':paths,
                    'errorType':type(exc).__name__,'error':str(exc),
                    'stage':json.loads(stage['spec']).get('kind') if stage else None})
            self.m.transaction(record_failure)
            if isinstance(exc, __import__('platform_completion').CompletionRejected):
                continuation.record_repair(job, actor, str(exc), paths=paths)
            raise

    def discard_invalid_finish(self, actor, job, request):
        """Retire a malformed tool-call-ID intent, preserving its complete audit.

        Never changes a valid execution receipt, company checkpoints or artifacts.
        The existing owner must finish fresh execution normally afterwards.
        """
        def run():
            j=self.m.job(job)
            self.m.require_open(job)
            if actor!='central' or j['state']!='RUNNING':
                raise ValueError('central repair of a running job required')
            old=self.db.execute('SELECT * FROM workflow_results WHERE job=? AND generation=?',(job,j['generation'])).fetchone()
            if not old or old['turn']!=request.get('invalidTurn') or not old['turn'].startswith(('exec-','call_','call-')):
                raise ValueError('exact malformed tool-call intent required')
            if not request.get('reason','').strip():raise ValueError('repair reason required')
            evidence=Path(request['evidence']).resolve(strict=True)
            stage=self.db.execute('SELECT work FROM workflow_stages WHERE job=?',(job,)).fetchone()
            if stage and stage['work']:raise ValueError('bound execution cannot be discarded')
            self.m.event(actor,'INVALID_FINISH_INTENT_RETIRED',job,{'prior':dict(old),'reason':request['reason'],'evidence':str(evidence),'sha256':hashlib.sha256(evidence.read_bytes()).hexdigest()})
            self.db.execute('DELETE FROM workflow_results WHERE job=? AND generation=? AND turn=?',(job,j['generation'],old['turn']))
        self.m.transaction(run)

    def result(self, actor, job, work, version, paths, reconcile=True):
        def run():
            j = self.m.job(job)
            self.m.require_open(job)
            s = self.db.execute('SELECT * FROM workflow_stages WHERE job=?',(job,)).fetchone()
            w = self.db.execute('SELECT * FROM work WHERE id=? AND version=?',(work,version)).fetchone()
            if j['owner']!=actor or j['state']!='RUNNING' or not w or w['actor']!=actor or w['created'] < s['started']:
                raise ValueError('claimed stage and fresh observed owner work required')
            # Scan/enqueue time is not execution time. A same-turn claim is valid,
            # but a delayed scan of pre-claim tool calls is not.
            timestamps=[]
            for call in json.loads(w['evidence']):
                try: timestamps.append(datetime.fromisoformat(call['timestamp'].replace('Z','+00:00')).timestamp())
                except (KeyError,ValueError,TypeError,AttributeError): pass
            if not timestamps or max(timestamps)<s['started']:
                raise ValueError('actual tool activity after claim required; scan time is insufficient')
            if not paths or self.db.execute('SELECT job FROM workflow_stages WHERE work=? AND job<>?',(work,job)).fetchone():
                raise ValueError('distinct observed work and output files required')
            files=[]
            for path in paths:
                p=Path(path).resolve(strict=True)
                files.append({'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()})
            self.db.execute('UPDATE workflow_stages SET work=?,version=?,files=? WHERE job=?',(work,version,json.dumps(files),job))
            self.db.execute("UPDATE jobs SET state='REVIEW',deadline=? WHERE id=?",(time.time()+1800,job))
        self.m.transaction(run)
        if reconcile: self.reconcile()

    def retry(self, actor, job):
        self.m.peer(actor)
        def run():
            j=self.m.job(job)
            self.m.require_open(job)
            if j['owner']!=actor or j['state']!='PAUSED': raise ValueError('paused owner required')
            if self.role_chain(job):
                receipt=self.db.execute("SELECT receipt FROM workflow_delivery WHERE job=? AND generation=? AND recipient=? AND purpose='repair' AND state='DISPATCHED'",(job,j['generation'],actor)).fetchone()
                try: accepted=receipt and json.loads(receipt[0]).get('returncode')==0
                except (TypeError,ValueError): accepted=False
                if not accepted: raise ValueError('exact dispatched repair receipt required')
                self.db.execute("UPDATE workflow_delivery SET state='CLAIMED' WHERE job=? AND generation=? AND recipient=? AND purpose='repair'",(job,j['generation'],actor))
            state='WAITING' if j['dependency'] and self.m.job(j['dependency'])['state'] not in ('VERIFIED','HANDED_OFF') else 'READY'
            self.db.execute("UPDATE jobs SET state=?,generation=generation+1,deadline=? WHERE id=?",(state,time.time()+1800,job))
            self.db.execute('UPDATE workflow_stages SET work=NULL,version=NULL,files=NULL,started=NULL WHERE job=?',(job,))
        self.m.transaction(run)
        self.reconcile()

    def resume_after_user(self, actor, job, reason):
        """Resume only a prepare stage paused for a resolved user-side blocker.

        ``AWAITING_USER`` is not a permanent completion state for draft
        preparation: the user may free a resume slot, authenticate, or make an
        equivalent non-model change and explicitly ask for the same authorized
        work to continue.  Preserve the old generation and its evidence, then
        create a new generation in the same owner lane.  This is deliberately
        not a general retry or a delivery acknowledgement.
        """
        self.m.peer(actor)
        if not reason.strip():
            raise ValueError('explicit user-resolved blocker reason required')
        from batch_continuation import Continuation
        continuation = Continuation(self.m)
        def run():
            j = self.m.job(job)
            self.m.require_open(job)
            stage = self.db.execute('SELECT spec FROM workflow_stages WHERE job=?', (job,)).fetchone()
            if j['owner'] != actor or j['state'] != 'AWAITING_USER' or not stage:
                raise ValueError('awaiting-user owner prepare required')
            if json.loads(stage['spec']).get('kind') != 'prepare':
                raise ValueError('only prepare may resume after a user action')
            prior = self.db.execute('SELECT * FROM prepare_batches WHERE job=? AND generation=?',
                                    (job, j['generation'])).fetchone()
            if not prior:
                raise ValueError('prepare batch required for user resume')
            if hashlib.sha256(Path(prior['manifest']).read_bytes()).hexdigest() != prior['manifest_hash']:
                raise ValueError('stale prepare manifest')
            items = json.loads(prior['items'])
            if not any(item.get('state') == 'BLOCKED' for item in items.values()):
                raise ValueError('a concrete blocked prepare item is required')
            resumed = {
                company: ({'state': 'PENDING', 'evidence': [], 'reason': ''}
                          if item.get('state') == 'BLOCKED' else item)
                for company, item in items.items()
            }
            next_generation = j['generation'] + 1
            self.db.execute("UPDATE jobs SET state='RUNNING',generation=?,progress=NULL,deadline=? WHERE id=?",
                            (next_generation, time.time() + 1800, job))
            self.db.execute('UPDATE workflow_stages SET work=NULL,version=NULL,files=NULL,started=? WHERE job=?',
                            (time.time(), job))
            self.db.execute('INSERT INTO prepare_batches VALUES(?,?,?,?,?,0)',
                            (job, next_generation, prior['manifest'], prior['manifest_hash'], json.dumps(resumed)))
            self.m.event(actor, 'USER_BLOCKER_RESUMED', job,
                         {'previousGeneration': j['generation'], 'generation': next_generation,
                          'reason': reason, 'resetCompanies': [c for c, i in items.items()
                                                               if i.get('state') == 'BLOCKED']})
        self.m.transaction(run)

    def deliver_confirmed_resume(self, actor, job, message_id, run=subprocess.run):
        """Relay a verified central user decision to an already dispatched, unclaimed prepare."""
        def reserve():
            j=self.m.job(job)
            self.m.require_open(job)
            if actor!='central' or j['state']!='READY' or j['owner']!='terra':
                raise ValueError('central and unclaimed prepare required')
            if self.db.execute('SELECT 1 FROM user_execution_holds WHERE job=?',(job,)).fetchone():
                raise ValueError('active user hold')
            args=(job,j['generation'],message_id)
            row=self.db.execute("SELECT detail FROM events WHERE job=? AND actor='central' AND kind='USER_RESUME_CONFIRMED' AND json_extract(detail,'$.generation')=? AND json_extract(detail,'$.source.message')=? ORDER BY id DESC LIMIT 1",args).fetchone()
            if not row: raise ValueError('matching human resume evidence required')
            decision=json.loads(row['detail'])
            stage=self.db.execute('SELECT spec FROM workflow_stages WHERE job=?',(job,)).fetchone()
            if json.loads(stage['spec'])['kind']!='prepare' or decision['finalSubmit'] is not False:
                raise ValueError('draft preparation only')
            files=self.db.execute('SELECT files FROM workflow_stages WHERE job=?',(j['dependency'],)).fetchone()
            release=decision['release']
            if release not in json.loads(files['files']) or hashlib.sha256(Path(release['path']).read_bytes()).hexdigest()!=release['sha256']:
                raise ValueError('stale release')
            receipt=self.db.execute("SELECT 1 FROM workflow_delivery WHERE job=? AND generation=? AND state='DISPATCHED' AND purpose='execute'",args[:2]).fetchone()
            if not receipt: raise ValueError('existing dispatch required')
            if self.db.execute("SELECT 1 FROM events WHERE job=? AND kind='USER_RESUME_DELIVERY_RESERVED' AND json_extract(detail,'$.generation')=? AND json_extract(detail,'$.message')=?",args).fetchone():
                raise ValueError('resume decision already relayed')
            self.m.event(actor,'USER_RESUME_DELIVERY_RESERVED',job,dict(generation=j['generation'],message=message_id))
            return j['owner'],j['generation'],decision
        owner,generation,decision=self.m.transaction(reserve)
        source=decision['source']
        prompt=(f"중앙 사용자 중단 해제. job={job} generation={generation}. 이전 중단 뒤 중앙 채팅에 사용자가 직접 남긴 최신 재개 지시입니다. "
                f"사용자 원문: {source['text']} 원문 채팅={source['thread']} turn={source['turn']} message={message_id}. "
                f"중앙 DB USER_RESUME_CONFIRMED에서 이 세대와 승인본을 확인할 수 있습니다. release={decision['release']}. "
                "아직 READY이면 기존 배정을 claim하세요. 이미 같은 세대가 RUNNING이면 이어서 진행하세요. "
                "실제 입력은 같은 job·generation의 prepare_batches.manifest와 manifest_hash를 확인해 연결된 최신 실행본을 사용하세요. "
                "위 release는 재개 승인 시점의 근거입니다. 이후 중앙이 갱신한 입력 설정과 이미 저장된 결과를 보존하세요. "
                "이후 새 중단 지시가 있으면 우선합니다. 웨이버스 서명과 최종 제출은 사용자 담당입니다.")
        queued=run([codex_executable(),'queue','--thread',THREADS[owner],'--message',prompt],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=30)
        queued.check_returncode()
        activation=activate_queued_delivery(queued,THREADS[owner],run=run)
        self.m.event(actor,'USER_RESUME_DELIVERED',job,dict(generation=generation,message=message_id,receipt=queued.stdout.strip(),activation=activation))
        return activation

    def retry_delivery(self, actor, job, reason):
        """One explicit retry after a known failure, never an ambiguous send."""
        def run():
            j=self.m.job(job)
            if j['owner']!=actor or not reason.strip(): raise ValueError('owner and repair reason required')
            purpose = {'READY':'execute','PAUSED':'repair'}.get(j['state'])
            if not purpose: raise ValueError('delivery no longer actionable')
            rows=self.db.execute("SELECT * FROM workflow_delivery WHERE job=? AND generation=? AND recipient=? AND purpose=? AND state='DISPATCH_FAILED'",(job,j['generation'],actor,purpose)).fetchall()
            if len(rows)!=1: raise ValueError('one definite failed delivery required; unknown sends need receipt investigation')
            row=rows[0]
            prior=self.db.execute("SELECT 1 FROM events WHERE kind='WORKFLOW_REDELIVERY' AND job=? AND json_extract(detail,'$.generation')=? AND (json_extract(detail,'$.purpose')=? OR json_extract(detail,'$.purpose') IS NULL)",(job,j['generation'],purpose)).fetchone()
            if prior:
                # A local state DB initialization failure occurs before queueing.
                # Permit one explicit recovery after its permissions are repaired,
                # but retain the fence for ambiguous sends and repeated failures.
                attempts=self.db.execute("SELECT COUNT(*) FROM events WHERE kind='WORKFLOW_REDELIVERY' AND job=? AND json_extract(detail,'$.generation')=?",(job,j['generation'])).fetchone()[0]
                try: failed=json.loads(row['receipt'])
                except (TypeError,ValueError): failed={}
                prequeue_db_failure=(failed.get('returncode')==1 and not failed.get('stdout') and 'Error: failed to initialize state database:' in failed.get('stderr',''))
                if attempts != 1 or not prequeue_db_failure:
                    raise ValueError('delivery retry budget exhausted')
            if not ((row['purpose']=='execute' and j['state']=='READY') or (row['purpose']=='repair' and j['state']=='PAUSED')):
                raise ValueError('delivery no longer actionable')
            self.m.event(actor,'WORKFLOW_REDELIVERY',job,{'generation':j['generation'],'purpose':purpose,'reason':reason,'priorReceipt':row['receipt']})
            self.db.execute("UPDATE workflow_delivery SET state='PENDING' WHERE job=? AND generation=? AND recipient=? AND purpose=?",(job,j['generation'],actor,row['purpose']))
        self.m.transaction(run)

    def dispatch(self, run=subprocess.run, limit=1):
        self.reconcile()
        def reserve():
            rows=self.db.execute("SELECT d.* FROM workflow_delivery d JOIN jobs j ON j.id=d.job WHERE d.state='PENDING' AND d.generation=j.generation AND NOT EXISTS(SELECT 1 FROM user_execution_holds h WHERE h.job=j.id) AND ((d.purpose='execute' AND j.state='READY') OR (d.purpose='review' AND j.state='REVIEW') OR (d.purpose='repair' AND j.state='PAUSED') OR (d.purpose='continue' AND j.state='RUNNING')) ORDER BY d.rowid LIMIT ?",(limit,)).fetchall()
            rows=[r for r in rows if not self.m.closed(r['job'])]
            for r in rows:
                self.db.execute("UPDATE workflow_delivery SET state='SENDING' WHERE job=? AND generation=? AND recipient=? AND purpose=?",tuple(r[k] for k in ('job','generation','recipient','purpose')))
            return rows
        rows=self.m.transaction(reserve)
        for r in rows:
            current=self.m.job(r['job'])
            if self.m.closed(r['job']) or current['generation']!=r['generation']:
                self.db.execute("UPDATE workflow_delivery SET state='CANCELLED' WHERE job=? AND generation=? AND recipient=? AND purpose=?",tuple(r[k] for k in ('job','generation','recipient','purpose')))
                continue
            s=self.db.execute('SELECT * FROM workflow_stages WHERE job=?',(r['job'],)).fetchone()
            spec=json.loads(s['spec'])
            environment_task=''
            if spec.get('environmentManifest'):
                from platform_completion import environment
                binding=spec['environmentManifest']
                p=Path(binding['path'])
                readiness={'ready':False,'category':'STALE_ENVIRONMENT_MANIFEST'}
                if p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest()==binding['sha256']:
                    readiness=environment(p,binding['company']) or {'ready':False,'category':'ENVIRONMENT_BINDING_MISSING'}
                if not readiness['ready'] and spec['kind']=='prepare' and readiness.get('category') in ('CDP_UNAVAILABLE','LOGIN_REQUIRED'):
                    environment_task='Use the approved browser setup. User handles login and MFA. Check environment: '+readiness['category']+' ' 
                elif not readiness['ready']:
                    self.db.execute("UPDATE workflow_delivery SET state='PENDING',receipt=? WHERE job=? AND generation=? AND recipient=? AND purpose=?",
                        (json.dumps({'environment':readiness}),r['job'],r['generation'],r['recipient'],r['purpose']))
                    continue
            dbpath=self.db.execute('PRAGMA database_list').fetchone()['file']
            message=(f"Authorized workflow {r['purpose']}: job={r['job']} generation={r['generation']}. "
                     f"Runtime={Path(__file__).parent}; database={dbpath}. "
                     "Read WORKFLOW.md and the registered stage. Delivery is not execution. No final application submission. "
                     + ("A completed model turn was observed while this authorized stage remained RUNNING. Continue the same stage without asking for approval again, do not repeat completed work, and call finish with the actual new turn and output paths. " if r['purpose']=='continue' else
                        "Investigate the stored rejection/stale-file evidence. Do not overwrite stale input. If repair is within this authorized task, retry your stage, claim, repair, and finish fresh work for independent review; otherwise report concrete blocker. " if r['purpose']=='repair' else
                        "Claim via workflow.py then perform the stage and call finish with actual current turn ID/output paths; the collector binds completed execution automatically for two peer reviews. " if r['purpose']=='execute' else
                        f"Independently review work={s['work']} version={s['version']} and exact result files={s['files']}; return verdict through peer_loop. ")
                     + environment_task + spec['task'])
            if spec['kind']=='prepare' and r['purpose'] in ('execute','repair'):
                from platform_completion import SITE_ONLY
                message += ' ' + SITE_ONLY
                message += " Use the filechooser and reopen the same saved ID."
            predecessor=self.db.execute('SELECT s.job,s.work,s.version,s.files FROM workflow_stages s JOIN jobs j ON j.dependency=s.job WHERE j.id=?',(r['job'],)).fetchone()
            if predecessor:
                evidence=json.dumps(dict(predecessor),ensure_ascii=False)
                if len(evidence)>8000:
                    # Windows CreateProcess has a bounded command line. Preserve
                    # every evidence hash in a content-addressed file instead.
                    digest=hashlib.sha256(evidence.encode('utf-8')).hexdigest()
                    evidence_dir=Path(dbpath).parent/'workflow-dispatch-evidence'
                    evidence_dir.mkdir(parents=True,exist_ok=True)
                    evidence_path=evidence_dir/(digest+'.json')
                    if not evidence_path.exists():
                        evidence_path.write_text(evidence,encoding='utf-8')
                    elif hashlib.sha256(evidence_path.read_bytes()).hexdigest()!=digest:
                        raise ValueError('dispatch evidence hash mismatch')
                    evidence=json.dumps({'path':str(evidence_path),'sha256':digest},ensure_ascii=False)
                message+=' Predecessor evidence (read exact files, reject stale input; if path/sha256 is supplied, verify and read that manifest): '+evidence
            if self.role_chain(r['job']):
                message=message.replace('automatically for two peer reviews','automatically for the single next named stage')
                message+=' User token-saving policy: do not call other models yourself. Use finish once; the controller dispatches the next stage. No peer fanout or repeated polling.'
            launch_attempted=False
            try:
                executable=codex_executable()
                if self.m.job(r['job'])['generation']!=r['generation'] or self.db.execute('SELECT 1 FROM user_execution_holds WHERE job=?',(r['job'],)).fetchone():
                    self.db.execute("UPDATE workflow_delivery SET state='CANCELLED' WHERE job=? AND generation=? AND recipient=? AND purpose=? AND state='SENDING'",tuple(r[k] for k in ('job','generation','recipient','purpose')))
                    continue
                launch_attempted=True
                out=run([executable,'queue','--thread',THREADS[r['recipient']],'--message',message],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=30,check=False)
                state='DISPATCHED' if out.returncode==0 else 'DISPATCH_FAILED'
                receipt=json.dumps({'returncode':out.returncode,'stdout':out.stdout[-1000:],'stderr':out.stderr[-1000:]})
            except Exception as exc:
                # CreateProcess error 206 happens before a child starts. Unlike a
                # timeout, it is a definite failed delivery, safe to repair once.
                state='DISPATCH_FAILED' if not launch_attempted or (isinstance(exc,OSError) and getattr(exc,'winerror',None)==206) else 'DISPATCH_UNKNOWN'
                receipt=repr(exc)
            recorded=self.db.execute("UPDATE workflow_delivery SET state=?,receipt=? WHERE job=? AND generation=? AND recipient=? AND purpose=? AND state='SENDING'",(state,receipt,*[r[k] for k in ('job','generation','recipient','purpose')])).rowcount
            if recorded and state == 'DISPATCHED' and self.m.job(r['job'])['generation']==r['generation'] and not self.db.execute('SELECT 1 FROM user_execution_holds WHERE job=?',(r['job'],)).fetchone():
                details=json.loads(receipt)
                details['activation']=activate_queued_delivery(out,THREADS[r['recipient']],run=run)
                self.db.execute('UPDATE workflow_delivery SET receipt=? WHERE job=? AND generation=? AND recipient=? AND purpose=?',
                    (json.dumps(details),*[r[k] for k in ('job','generation','recipient','purpose')]))
        return len(rows)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['register','reconcile','dispatch','claim','result','finish','discard-invalid-finish','retry','resume-after-user','deliver-confirmed-resume','reject','redeliver','close-submitted','extend-discovery','status'])
    p.add_argument('--reason',default='');p.add_argument('--db',default=str(DEFAULT_DB));p.add_argument('--file');p.add_argument('--actor');p.add_argument('--job');a=p.parse_args()
    if a.action == "status":
        from workflow_status import read_snapshot
        try:
            print(json.dumps(read_snapshot(a.db, a.job), ensure_ascii=False))
        except (OSError, ValueError) as exc:
            p.exit(2, "Status unavailable: " + str(exc) + "\n")
        raise SystemExit(0)
    w=Workflow(Manager(a.db))
    if a.action=='register':
        plan=json.loads(Path(a.file).read_text(encoding='utf-8-sig'))
        if plan.get('reviewPolicy')=='role-chain':
            from workflow_entry import begin
            from peer_collector import read_status
            print(begin(plan,a.db,read_status(Path(__file__).with_name('state')/'peer-collector-status.json')))
        else: w.register(plan)
    elif a.action=='extend-discovery':
        from workflow_entry import require_ready
        from peer_collector import read_status
        require_ready(read_status(Path(__file__).with_name('state')/'peer-collector-status.json'),a.db)
        print(w.extend_discovery(a.actor,a.job,json.loads(Path(a.file).read_text(encoding='utf-8-sig'))))
    elif a.action=='close-submitted': print(w.close_submitted(a.actor,a.job,a.file))
    elif a.action=='result': w.result(a.actor,a.job,**json.loads(Path(a.file).read_text(encoding='utf-8-sig')))
    elif a.action=='finish': w.finish(a.actor,a.job,**json.loads(Path(a.file).read_text(encoding='utf-8-sig')))
    elif a.action=='discard-invalid-finish': w.discard_invalid_finish(a.actor,a.job,json.loads(Path(a.file).read_text(encoding='utf-8-sig')))
    elif a.action=='redeliver':
        from workflow_entry import guarded_redeliver
        from peer_collector import read_status
        guarded_redeliver(w,a.actor,a.job,a.reason,read_status(Path(__file__).with_name('state')/'peer-collector-status.json'),a.db)
    elif a.action=='reject': w.request_revision(a.actor,a.job,a.reason,a.file)
    elif a.action == 'deliver-confirmed-resume': print(w.deliver_confirmed_resume(a.actor,a.job,a.reason))
    elif a.action == 'resume-after-user':
        w.resume_after_user(a.actor,a.job,a.reason)
    elif a.action in ('claim','retry'):
        if w.role_chain(a.job):
            from workflow_entry import require_ready
            from peer_collector import read_status
            require_ready(read_status(Path(__file__).with_name('state')/'peer-collector-status.json'),a.db)
        print(getattr(w,a.action)(a.actor,a.job))
    else: print(getattr(w,a.action)())
