"""Durable peer review and liveness monitor. Does not drive a browser or an LLM.

Local trusted callers identify themselves; actor strings are not authentication.
Dispatch requests remain PENDING until a supported adapter acknowledges them.
"""
import argparse
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from evidence import bind, check


PEERS = ("central", "sol", "terra", "search")
DEFAULT_DB = Path(__file__).with_name("state") / "loop.sqlite3"
RECOVERY_LEASE_SECONDS = 300

# This is a recovery policy, not a review policy.  A stalled worker gets one
# primary repair owner.  The expensive central judgement is the second stage
# only for Terra's execution failures.  Peer review remains independently
# governed by peer_loop/Handoffs.
RECOVERY_ROUTES = {
    "central": ("sol",),
    "sol": ("central",),
    "terra": ("sol", "central"),
    "search": ("central",),
}


class Manager:
    def __init__(self, db=DEFAULT_DB):
        Path(db).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS jobs(
          id TEXT PRIMARY KEY, owner TEXT NOT NULL, state TEXT NOT NULL,
          resource TEXT NOT NULL, dependency TEXT, deadline REAL NOT NULL,
          generation INTEGER NOT NULL DEFAULT 1, progress TEXT, artifact TEXT,
          digest TEXT);
        CREATE TABLE IF NOT EXISTS incidents(
          id INTEGER PRIMARY KEY, job TEXT NOT NULL, kind TEXT NOT NULL,
          generation INTEGER NOT NULL, reporter TEXT NOT NULL, subject TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'OPEN', evidence TEXT NOT NULL,
          UNIQUE(job,kind,generation));
        CREATE TABLE IF NOT EXISTS outbox(
          id INTEGER PRIMARY KEY, incident INTEGER NOT NULL, recipient TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'PENDING', receipt TEXT,
          UNIQUE(incident,recipient));
        CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL,
          kind TEXT NOT NULL, job TEXT, detail TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS monitor(
          id INTEGER PRIMARY KEY CHECK(id=1), heartbeat REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS review_assignments(
          assignment_key TEXT NOT NULL, reviewer TEXT NOT NULL,
          job TEXT NOT NULL, generation INTEGER NOT NULL,
          state TEXT NOT NULL, evidence TEXT NOT NULL,
          PRIMARY KEY(assignment_key,reviewer));
        CREATE TABLE IF NOT EXISTS recovery_leases(
          job TEXT NOT NULL, generation INTEGER NOT NULL,
          incident INTEGER NOT NULL UNIQUE, recipient TEXT NOT NULL,
          stage INTEGER NOT NULL, state TEXT NOT NULL,
          claimed REAL, deadline REAL, evidence TEXT,
          PRIMARY KEY(job,generation));
        """)
        self.db.execute("""CREATE TABLE IF NOT EXISTS rework_requests(
          parent TEXT PRIMARY KEY, owner TEXT NOT NULL, state TEXT NOT NULL,
          child TEXT UNIQUE, created REAL NOT NULL, claimed REAL, detail TEXT NOT NULL)""")
        # ``work`` rows are immutable observations of individual model turns.
        # A revised artifact is not a new logical assignment, so revisions map
        # many observed turns back to one root work id.
        self.db.execute("""CREATE TABLE IF NOT EXISTS work_lineage(
          observed_work TEXT PRIMARY KEY, logical_work TEXT NOT NULL,
          revision INTEGER NOT NULL, UNIQUE(logical_work,revision))""")
        rework_columns = {r["name"] for r in self.db.execute("PRAGMA table_info(rework_requests)")}
        if "revision" not in rework_columns:
            self.db.execute("ALTER TABLE rework_requests ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
        if "revision_work" not in rework_columns:
            self.db.execute("ALTER TABLE rework_requests ADD COLUMN revision_work TEXT")
            self.db.execute("UPDATE rework_requests SET revision_work=child WHERE child IS NOT NULL")
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(jobs)")}
        for name in ("contract", "contract_digest", "expected_artifact", "check_result"):
            if name not in columns:
                self.db.execute(f"ALTER TABLE jobs ADD COLUMN {name} TEXT")
        self.db.executescript("""
        CREATE TRIGGER IF NOT EXISTS cancelled_job_fence
        BEFORE UPDATE OF state,generation ON jobs
        WHEN OLD.state='CANCELLED' AND (NEW.state<>OLD.state OR NEW.generation<>OLD.generation)
        BEGIN SELECT RAISE(ABORT,'closed job immutable; use explicit new work'); END;
        CREATE TABLE IF NOT EXISTS user_execution_holds(job TEXT PRIMARY KEY, reason TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS user_execution_hold_fence
        BEFORE UPDATE OF state,generation ON jobs
        WHEN EXISTS(SELECT 1 FROM user_execution_holds WHERE job=OLD.id)
          AND (NEW.state NOT IN ('PAUSED','CANCELLED') OR NEW.generation<>OLD.generation)
        BEGIN SELECT RAISE(ABORT,'execution stopped by user'); END;
        CREATE TRIGGER IF NOT EXISTS verified_job_fence
        BEFORE UPDATE OF state,generation ON jobs
        WHEN OLD.state='VERIFIED' AND (NEW.state NOT IN ('VERIFIED','CANCELLED') OR NEW.generation<>OLD.generation)
        BEGIN SELECT RAISE(ABORT,'verified result immutable; use explicit new work'); END;
        """)

    def closed(self, job):
        """Terminal work is not a recovery candidate. Handoff is not final approval."""
        row = self.job(job)
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_retirements'").fetchone():
            retired=self.db.execute('SELECT 1 FROM workflow_retirements r JOIN workflow_stages s ON s.plan=r.plan WHERE s.job=?',(job,)).fetchone()
            if retired: return True
        if row['state'] in ('CANCELLED', 'VERIFIED'):
            return True
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_stages'").fetchone():
            return row['state']=='AWAITING_USER'
        terminal = self.db.execute('''SELECT j.state,j.id FROM workflow_stages s
            JOIN workflow_stages t ON t.plan=s.plan JOIN jobs j ON j.id=t.job
            WHERE s.job=? ORDER BY t.ordinal DESC LIMIT 1''',(job,)).fetchone()
        if terminal and terminal['state']=='CANCELLED':
            return True
        if terminal and terminal['state']=='AWAITING_USER':
            # Preparation blockers belong to the terminal stage. They do not
            # reopen already-delivered ancestor results or mutable registries.
            stage=self.db.execute('SELECT work FROM workflow_stages WHERE job=?',(job,)).fetchone()
            if job != terminal['id'] and stage and stage['work']:
                return True
            batch=None
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='prepare_batches'").fetchone():
                batch=self.db.execute('SELECT items FROM prepare_batches WHERE job=? AND generation=(SELECT generation FROM jobs WHERE id=?)',(terminal['id'],terminal['id'])).fetchone()
            if not batch or all(x.get('state')=='VERIFIED' for x in json.loads(batch['items']).values()):
                return True
        if terminal and self.db.execute("SELECT 1 FROM events WHERE job=? AND kind='USER_SUBMISSION_RECONCILED'",(terminal['id'],)).fetchone():
            return True
        return False

    def require_open(self, job):
        if self.closed(job):
            raise ValueError('closed job/plan; explicit new work required')

    def retire_requests(self, job):
        """Retire pending control work only; preserve job results and delivery receipts."""
        self.db.execute("UPDATE incidents SET state='CLOSED' WHERE job=?",(job,))
        self.db.execute("UPDATE outbox SET state='CANCELLED' WHERE incident IN (SELECT id FROM incidents WHERE job=?) AND state IN ('PENDING','LEASED','BLOCKED')",(job,))
        self.db.execute("UPDATE recovery_leases SET state='CANCELLED' WHERE job=? AND state IN ('PENDING','LEASED','BLOCKED')",(job,))
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_delivery'").fetchone():
            self.db.execute("UPDATE workflow_delivery SET state='CANCELLED' WHERE job=? AND state IN ('PENDING','DISPATCH_FAILED')",(job,))

    def retire_obsolete_recoveries(self):
        """Retire old-generation control work, preserving execution evidence."""
        self.db.execute("""UPDATE outbox SET state='CANCELLED'
            WHERE state IN ('PENDING','SENDING','LEASED','BLOCKED','DISPATCHED','DISPATCH_UNKNOWN','DISPATCH_FAILED')
            AND incident IN (SELECT i.id FROM incidents i JOIN jobs j ON j.id=i.job
                             WHERE i.generation<j.generation)""")
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_delivery'").fetchone():
            self.db.execute("""UPDATE workflow_delivery SET state='CANCELLED'
                WHERE generation<(SELECT generation FROM jobs WHERE id=workflow_delivery.job)
                AND state IN ('PENDING','SENDING','DISPATCHED','DISPATCH_UNKNOWN','DISPATCH_FAILED')""")
        rows=self.db.execute("SELECT l.* FROM recovery_leases l JOIN jobs j ON j.id=l.job WHERE l.generation<>j.generation AND l.state IN ('PENDING','LEASED','BLOCKED')").fetchall()
        for row in rows:
            self.db.execute("UPDATE recovery_leases SET state='CANCELLED' WHERE job=? AND generation=?",(row['job'],row['generation']))
            self.db.execute("UPDATE outbox SET state='CANCELLED' WHERE incident=? AND state IN ('PENDING','LEASED','BLOCKED')",(row['incident'],))
            self.db.execute("UPDATE incidents SET state='CLOSED' WHERE id=?",(row['incident'],))
            self.event('system','OBSOLETE_RECOVERY_RETIRED',row['job'],{'incident':row['incident'],'generation':row['generation'],'currentGeneration':self.job(row['job'])['generation']})

    def transaction(self, fn):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            result = fn()
            self.db.execute("COMMIT")
            return result
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def event(self, actor, kind, job, detail):
        self.db.execute("INSERT INTO events(at,actor,kind,job,detail) VALUES(?,?,?,?,?)",
                        (time.time(), actor, kind, job, json.dumps(detail, ensure_ascii=False)))

    def peer(self, actor):
        if actor not in PEERS:
            raise ValueError("unknown actor")

    def job(self, ident):
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone()
        if row is None:
            raise ValueError("job missing")
        return row

    def incident(self, job, kind, reporter, evidence):
        row = self.job(job)
        if self.closed(job):
            self.event(reporter,'CLOSED_JOB_REPORT',job,{'kind':kind,'evidence':evidence})
            return None
        self.db.execute(
            "INSERT OR IGNORE INTO incidents(job,kind,generation,reporter,subject,evidence)"
            " VALUES(?,?,?,?,?,?)",
            (job, kind, row["generation"], reporter, row["owner"], evidence))
        incident = self.db.execute(
            "SELECT id FROM incidents WHERE job=? AND kind=? AND generation=?",
            (job, kind, row["generation"])).fetchone()["id"]
        self.ensure_recovery_lease(row, incident)
        return incident

    def recovery_recipient(self, owner, stage):
        route = RECOVERY_ROUTES.get(owner)
        if route is None:
            raise ValueError("recovery route missing")
        return route[stage] if stage < len(route) else None

    def ensure_recovery_lease(self, row, incident):
        """Create exactly one active recovery lane for a job generation.

        Different detectors may report the same failure with different kinds.
        Incidents preserve those signals, while this lease prevents those
        signals from creating concurrent repair executions.
        """
        if self.closed(row['id']):
            self.retire_requests(row['id'])
            return None
        active = self.db.execute(
            "SELECT * FROM recovery_leases WHERE job=? AND generation=?",
            (row["id"], row["generation"])).fetchone()
        if active:
            # A terminal old incident must not swallow a distinct new defect.
            # Same/older incident never reopens, so retries remain bounded.
            if active['state'] not in ('BLOCKED','CANCELLED','RECOVERY_REPORTED') or incident <= active['incident']:
                return dict(active)
            self.db.execute('DELETE FROM recovery_leases WHERE job=? AND generation=?',
                            (row['id'],row['generation']))
            self.event('system','RECOVERY_TERMINAL_SUPERSEDED',row['id'],
                       {'previousIncident':active['incident'],'newIncident':incident})
        recipient = self.recovery_recipient(row["owner"], 0)
        # Explicit token-saving role chain: only the assigned worker is woken
        # for its stalled task. Astra is not an all-purpose escalation target.
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_plans'").fetchone():
            from workflow import Workflow
            plan=self.db.execute('SELECT p.body FROM workflow_plans p JOIN workflow_stages s ON s.plan=p.id WHERE s.job=?',(row['id'],)).fetchone()
            if plan and json.loads(plan['body']).get('reviewPolicy')=='role-chain':
                recipient=row['owner']
        signal=self.db.execute('SELECT kind FROM incidents WHERE id=?',(incident,)).fetchone()
        if signal and signal[0].startswith('PREPARE_STEP_STALLED:'):
            recipient='central'
        if signal and signal[0] == 'WORKFLOW_REPAIR_STALLED' and self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='workflow_delivery'"
        ).fetchone():
            repair = self.db.execute(
                "SELECT DISTINCT recipient FROM workflow_delivery WHERE job=? AND generation=? AND purpose='repair' AND state!='CANCELLED'",
                (row['id'], row['generation']),
            ).fetchall()
            if len(repair) == 1:
                recipient = repair[0]['recipient']
        if recipient is None:
            return None
        self.db.execute(
            "INSERT INTO recovery_leases VALUES(?,?,?,?,?,'PENDING',NULL,NULL,NULL)",
            (row["id"], row["generation"], incident, recipient, 0))
        self.db.execute("INSERT OR IGNORE INTO outbox(incident,recipient) VALUES(?,?)",
                        (incident, recipient))
        self.event("system", "RECOVERY_LEASE_READY", row["id"],
                   {"incident": incident, "recipient": recipient, "stage": 0})
        return dict(self.db.execute("SELECT * FROM recovery_leases WHERE incident=?",
                                    (incident,)).fetchone())

    def claim_recovery(self, actor, incident):
        self.peer(actor)
        now = time.time()
        lease = self.db.execute("SELECT * FROM recovery_leases WHERE incident=?", (incident,)).fetchone()
        if not lease or lease["recipient"] != actor:
            raise ValueError("recovery lease not assigned to actor")
        current = self.job(lease['job'])
        if self.closed(lease['job']):
            raise ValueError('obsolete recovery: closed job/plan')
        if current['generation'] != lease['generation'] or current['state'] not in ('READY','RUNNING','PAUSED'):
            raise ValueError('obsolete recovery: current generation/state no longer matches')
        if lease["state"] == "LEASED":
            return dict(lease)
        if lease["state"] != "PENDING":
            raise ValueError("recovery lease is not claimable")
        self.db.execute("UPDATE recovery_leases SET state='LEASED',claimed=?,deadline=? WHERE incident=?",
                        (now, now + RECOVERY_LEASE_SECONDS, incident))
        self.db.execute("UPDATE outbox SET state='LEASED' WHERE incident=? AND recipient=?",
                        (incident, actor))
        self.event(actor, "RECOVERY_LEASE_CLAIMED", lease["job"],
                   {"incident": incident, "stage": lease["stage"]})
        return dict(self.db.execute("SELECT * FROM recovery_leases WHERE incident=?", (incident,)).fetchone())

    def escalate_recovery(self, lease, reason):
        job = self.job(lease["job"])
        if self.closed(job['id']):
            self.retire_requests(job['id'])
            return {'state':'CANCELLED','reason':'closed job/plan'}
        next_stage = lease["stage"] + 1
        recipient = self.recovery_recipient(job["owner"], next_stage)
        # A role-chain keeps the first repair with the assigned executor, but
        # it must not suppress escalation after that executor has recorded a
        # bounded failed recovery.  Otherwise a self-routed incident ends in
        # BLOCKED with no independent diagnosis or controller action.
        if recipient is None:
            self.db.execute("UPDATE recovery_leases SET state='BLOCKED',evidence=? WHERE incident=?",
                            (reason, lease["incident"]))
            self.db.execute("UPDATE outbox SET state='BLOCKED' WHERE incident=? AND recipient=?",
                            (lease["incident"], lease["recipient"]))
            self.event("system", "RECOVERY_BLOCKED", lease["job"],
                       {"incident": lease["incident"], "reason": reason})
            return dict(self.db.execute("SELECT * FROM recovery_leases WHERE incident=?",
                                        (lease["incident"],)).fetchone())
        self.db.execute("UPDATE outbox SET state='ESCALATED' WHERE incident=? AND recipient=?",
                        (lease["incident"], lease["recipient"]))
        self.db.execute("INSERT OR IGNORE INTO outbox(incident,recipient) VALUES(?,?)",
                        (lease["incident"], recipient))
        self.db.execute("UPDATE recovery_leases SET recipient=?,stage=?,state='PENDING',claimed=NULL,deadline=NULL,evidence=? WHERE incident=?",
                        (recipient, next_stage, reason, lease["incident"]))
        self.event("system", "RECOVERY_ESCALATED", lease["job"],
                   {"incident": lease["incident"], "recipient": recipient,
                    "stage": next_stage, "reason": reason})
        return dict(self.db.execute("SELECT * FROM recovery_leases WHERE incident=?",
                                    (lease["incident"],)).fetchone())

    def report_recovery(self, actor, incident, outcome, evidence):
        self.peer(actor)
        if outcome not in ("RECOVERED", "ESCALATE") or not isinstance(evidence, str) or not evidence.strip():
            raise ValueError("recovery outcome and evidence required")
        lease = self.db.execute("SELECT * FROM recovery_leases WHERE incident=?", (incident,)).fetchone()
        if not lease or lease["recipient"] != actor or lease["state"] != "LEASED":
            raise ValueError("claimed current recovery lease required")
        if outcome == "ESCALATE":
            return self.escalate_recovery(lease, evidence)
        # This records an operator result only.  It does not mark a job or
        # application complete; Harness evidence/verification remains required.
        self.db.execute("UPDATE recovery_leases SET state='RECOVERY_REPORTED',evidence=? WHERE incident=?",
                        (evidence, incident))
        self.db.execute("UPDATE outbox SET state='RECOVERY_REPORTED' WHERE incident=? AND recipient=?",
                        (incident, actor))
        self.event(actor, "RECOVERY_REPORTED", lease["job"],
                   {"incident": incident, "evidence": evidence})
        return dict(self.db.execute("SELECT * FROM recovery_leases WHERE incident=?", (incident,)).fetchone())

    def apply(self, command):
        actor, action = command["actor"], command["action"]
        self.peer(actor)
        def run():
            if action == "claim_recovery":
                return self.claim_recovery(actor, command["incident"])
            if action == "report_recovery":
                return self.report_recovery(actor, command["incident"], command["outcome"], command["evidence"])
            ident = command.get("job")
            now = time.time()
            if action == "register":
                owner = command["owner"]
                self.peer(owner)
                dependency = command.get("dependency")
                if dependency:
                    dependency_ready = self.job(dependency)["state"] == "VERIFIED"
                seconds = command.get("timeoutSeconds", 300)
                if not 1 <= seconds <= 86400:
                    raise ValueError("timeoutSeconds must be 1..86400")
                self.db.execute(
                    "INSERT INTO jobs(id,owner,state,resource,dependency,deadline) VALUES(?,?,?,?,?,?)",
                    (ident, owner, "WAITING" if dependency and not dependency_ready else "READY",
                     command["resource"], dependency, now + seconds))
                if command.get("contract"):
                    contract, digest, artifact = bind(command["contract"], ident)
                    self.db.execute(
                        "UPDATE jobs SET contract=?,contract_digest=?,expected_artifact=? WHERE id=?",
                        (contract, digest, artifact, ident))
            else:
                row = self.job(ident)
                if action == "report":
                    self.incident(ident, command["kind"], actor, command["evidence"])
                elif action == "release_user_hold":
                    if actor != 'central' or not command.get('reason','').strip():
                        raise ValueError('central and explicit resume reason required')
                    self.db.execute('DELETE FROM user_execution_holds WHERE job=?',(ident,))
                elif action == "pause":
                    # Pausing execution is permitted to any peer; resumption is explicit.
                    if self.closed(ident) or row['state'] in ('HANDED_OFF','AWAITING_USER'):
                        raise ValueError("terminal job cannot be paused")
                    self.db.execute("UPDATE jobs SET state='PAUSED' WHERE id=?", (ident,))
                    if command.get('userStopReason'):
                        if actor != 'central': raise ValueError('central required for user hold')
                        self.db.execute('INSERT OR REPLACE INTO user_execution_holds VALUES(?,?)',(ident,command['userStopReason']))
                elif action in ("claim", "progress", "submit"):
                    self.require_open(ident)
                    if row["owner"] != actor or command["generation"] != row["generation"]:
                        raise ValueError("owner or fencing generation mismatch")
                    if action == "claim":
                        if row["state"] != "READY":
                            raise ValueError("not ready")
                        # Role-chain receipt and claim are committed atomically.
                        has_workflow = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_stages'").fetchone()
                        linked = self.db.execute("SELECT p.body FROM workflow_stages s JOIN workflow_plans p ON p.id=s.plan WHERE s.job=?",(ident,)).fetchone() if has_workflow else None
                        if linked and json.loads(linked[0]).get('reviewPolicy') == 'role-chain':
                            delivery = self.db.execute("SELECT receipt FROM workflow_delivery WHERE job=? AND generation=? AND recipient=? AND purpose='execute' AND state='DISPATCHED'",(ident,row['generation'],actor)).fetchone()
                            try: accepted = delivery and json.loads(delivery[0]).get('returncode') == 0
                            except (TypeError,ValueError): accepted = False
                            if not accepted: raise ValueError('exact dispatched workflow receipt required before claim')
                            self.db.execute("UPDATE workflow_delivery SET state='CLAIMED' WHERE job=? AND generation=? AND recipient=? AND purpose='execute'",(ident,row['generation'],actor))
                        conflict = self.db.execute(
                            "SELECT id FROM jobs WHERE resource=? AND state IN ('RUNNING','PAUSED') AND id<>?",
                            (row["resource"], ident)).fetchone()
                        if conflict:
                            raise ValueError("resource already owned")
                        self.db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?", (ident,))
                    elif action == "progress":
                        if row["state"] != "RUNNING" or not command.get("evidence"):
                            raise ValueError("running job and execution evidence required")
                        self.db.execute("UPDATE jobs SET progress=?,deadline=? WHERE id=?",
                                        (command["evidence"], now + 300, ident))
                    else:
                        if row["state"] != "RUNNING":
                            raise ValueError("not running")
                        artifact = Path(command["artifact"]).resolve(strict=True)
                        if not row["expected_artifact"] or str(artifact) != row["expected_artifact"]:
                            raise ValueError("registered artifact required")
                        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
                        self.db.execute("UPDATE jobs SET state='REVIEW',artifact=?,digest=?,deadline=? WHERE id=?",
                                        (str(artifact), digest, now + 300, ident))
                        # Submission alone must not bypass the execution-to-review gate.
                        # assign_review is the sole creation path for review assignments.
                elif action == "verify":
                    if row["state"] != "REVIEW" or actor == row["owner"]:
                        raise ValueError("independent reviewer required")
                    if command.get("generation") != row["generation"]:
                        raise ValueError("stale generation")
                    result = check(row, actor)
                    # A syntax check is not application completion. No incident
                    # closure or dependency release until a semantic adapter exists.
                    self.db.execute("UPDATE jobs SET state='CHECKED',check_result=? WHERE id=?",
                                    (json.dumps(result), ident))
                elif action == "assign_review":
                    from review_guard import evaluate
                    assignment = evaluate(row, command)
                    for reviewer in assignment["reviewers"]:
                        self.db.execute(
                            "INSERT OR IGNORE INTO review_assignments VALUES(?,?,?,?,?,?)",
                            (assignment["assignmentKey"], reviewer, ident,
                             row["generation"], "READY_TO_DISPATCH", json.dumps(assignment)))
                elif action == "transfer":
                    raise ValueError("transfer disabled until incident-bound worker-stop adapter exists")
                elif action == "ack_dispatch":
                    raise ValueError("delivery acknowledgement requires supported adapter; manual receipt disabled")
                else:
                    raise ValueError("unknown action")
            self.event(actor, action, ident, command)
            return dict(self.job(ident))
        return self.transaction(run)

    def ingest(self, inbox):
        """Persist unresolved harness signals without starting application work."""
        for file in Path(inbox).glob("*.json"):
            try:
                signal = json.loads(file.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if signal.get("status") == "RESOLVED":
                continue
            ident = "signal:" + hashlib.sha256(str(file.resolve()).encode()).hexdigest()
            def run():
                contract = signal.get("source", {}).get("contractPath") or str(file.resolve())
                self.db.execute(
                    "INSERT OR IGNORE INTO jobs(id,owner,state,resource,deadline) VALUES(?,?,?,?,?)",
                    (ident, "central", "PAUSED", contract, time.time()))
                self.incident(ident, "HARNESS_ANOMALY", "monitor", str(file.resolve()))
            self.transaction(run)

    def reconcile_workflows(self):
        from workflow import Workflow
        workflow = Workflow(self)
        workflow.reconcile()
        return workflow.dispatch(limit=1)

    def tick(self, now=None):
        now = time.time() if now is None else now
        def run():
            self.retire_obsolete_recoveries()
            for row in self.db.execute(
                    "SELECT * FROM jobs WHERE state IN ('READY','RUNNING','REVIEW') AND deadline<?",
                    (now,)).fetchall():
                kind = {"READY": "NOT_STARTED", "RUNNING": "NO_PROGRESS", "REVIEW": "REVIEW_STALLED"}[row["state"]]
                self.incident(row["id"], kind, "monitor", f"deadline exceeded at {now}")
            for lease in self.db.execute(
                    "SELECT * FROM recovery_leases WHERE state='LEASED' AND deadline<?", (now,)).fetchall():
                self.escalate_recovery(lease, f"recovery lease expired at {now}")
            self.db.execute("INSERT OR REPLACE INTO monitor VALUES(1,?)", (now,))
        self.transaction(run)

    def observe_sessions(self, specification):
        """Monitor configured peer turns; never infer job completion from a tool."""
        from observe_session import observe
        for entry in json.loads(Path(specification).read_text(encoding="utf-8")):
            result = observe(entry["session"], entry["turn"], entry["markers"])
            result["outboxId"] = entry.get("outboxId")
            job = entry["job"]
            self.job(job)
            def run():
                previous = self.db.execute(
                    "SELECT detail FROM events WHERE job=? AND kind='session-observation' ORDER BY id DESC LIMIT 1",
                    (job,)).fetchone()
                # Only record changes in observed calls, not every growing log hash.
                if previous:
                    old = json.loads(previous["detail"])
                    if all(old.get(k) == result.get(k) for k in
                           ("calls", "outboxId", "session", "turn", "markerSha256")):
                        return
                self.event("monitor", "session-observation", job, result)
                if entry.get("outboxId") is not None:
                    message = self.db.execute(
                        "SELECT o.*,i.job,i.generation FROM outbox o JOIN incidents i ON i.id=o.incident WHERE o.id=?",
                        (entry["outboxId"],)).fetchone()
                    from role_routing import THREADS as peers
                    if not message or message["job"] != job:
                        raise ValueError("outbox job mismatch")
                    if peers[message["recipient"]] not in Path(entry["session"]).name:
                        raise ValueError("outbox recipient/session mismatch")
                    if job not in entry["markers"]:
                        raise ValueError("job-specific observation marker required")
                    if message["generation"] != self.job(job)["generation"]:
                        raise ValueError("stale dispatch generation")
                    if any(c["outputObserved"] for c in result["calls"]):
                        # Observation, not semantic success or application completion.
                        self.db.execute("UPDATE outbox SET state='PEER_TOOL_ACTIVITY',receipt=? WHERE id=?",
                                        (json.dumps(result), entry["outboxId"]))
            self.transaction(run)

    def sync_rework(self):
        """Derive revisions from rejection without minting a new logical work."""
        self.peer_reviews()
        def run():
            # Any reviewer can report a defect, but all observations resolve to
            # one logical root.  Preserve the observed turn for audit rather
            # than presenting it as a second user-visible work item.
            for observed in self.db.execute("""SELECT DISTINCT w.id,w.actor,w.state FROM work w
                JOIN reviews r ON r.work=w.id WHERE r.verdict='REVISE'""").fetchall():
                lineage=self.db.execute("SELECT * FROM work_lineage WHERE observed_work=?",(observed["id"],)).fetchone()
                if lineage is None:
                    self.db.execute("INSERT INTO work_lineage VALUES(?,?,0)",(observed["id"],observed["id"]))
                    logical, revision=observed["id"], 0
                else:
                    logical, revision=lineage["logical_work"], lineage["revision"]
                request=self.db.execute("SELECT * FROM rework_requests WHERE parent=?",(logical,)).fetchone()
                if request is None:
                    inserted=self.db.execute("""INSERT INTO rework_requests
                        (parent,owner,state,child,created,claimed,detail,revision,revision_work)
                        VALUES(?,?, 'READY',NULL,?,NULL,?,1,NULL)""",
                        (logical,observed["actor"],time.time(),"independent review requested changes")).rowcount
                    if inserted:
                        self.event("system","REWORK_REQUESTED",logical,
                                   {"owner":observed["actor"],"revision":1})
            # A submitted revision can be accepted without containing a REVISE
            # verdict, so its terminal state must be consumed independently of
            # the defect-discovery query above.
            for request in self.db.execute("SELECT * FROM rework_requests WHERE state='REVIEW'").fetchall():
                observed_work=request["revision_work"] or request["child"]
                observed=self.db.execute("SELECT state FROM work WHERE id=?",(observed_work,)).fetchone()
                if not observed or observed["state"] not in ("PEER_REVIEW_ACCEPTED","REWORK","REVIEW_CONFLICT"):
                    continue
                if observed["state"]=="PEER_REVIEW_ACCEPTED":
                    state="REVISION_ACCEPTED"
                    self.db.execute("UPDATE rework_requests SET state=? WHERE parent=?",(state,request["parent"]))
                else:
                    state="READY"
                    self.db.execute("""UPDATE rework_requests SET state='READY',revision=revision+1,
                        revision_work=NULL,child=NULL,claimed=NULL,detail=? WHERE parent=?""",
                        ("revision rejected; another revision required",request["parent"]))
                self.event("system","REWORK_REVISION_RESULT",request["parent"],
                           {"observedWork":observed_work,"revision":request["revision"],"state":state})
        self.transaction(run)

    def rework(self, actor, parent, action, child=None):
        self.peer(actor); self.sync_rework()
        def run():
            row=self.db.execute("SELECT * FROM rework_requests WHERE parent=?",(parent,)).fetchone()
            if not row or row["owner"]!=actor: raise ValueError("repair owner required")
            if action=="claim":
                if row["state"]!='READY': raise ValueError("repair not ready")
                self.db.execute("UPDATE rework_requests SET state='RUNNING',claimed=? WHERE parent=?",(time.time(),parent))
            elif action=="submit":
                # ``child`` is retained as a backwards-compatible argument
                # name.  It is an observed revision turn, never a new logical
                # work item.
                c=self.db.execute("SELECT * FROM work WHERE id=?",(child,)).fetchone()
                original=self.db.execute("SELECT * FROM work WHERE id=?",(parent,)).fetchone()
                if row["state"]!='RUNNING' or not c or c['actor']!=actor or c['turn']==original['turn'] or c['created']<row['claimed']:
                    raise ValueError("new observed revision evidence after repair claim required")
                prior=self.db.execute("SELECT * FROM work_lineage WHERE observed_work=?",(child,)).fetchone()
                if prior and (prior["logical_work"]!=parent or prior["revision"]!=row["revision"]):
                    raise ValueError("observed revision already belongs to another logical work")
                self.db.execute("INSERT OR IGNORE INTO work_lineage VALUES(?,?,?)",
                                (child,parent,row["revision"]))
                self.db.execute("UPDATE rework_requests SET state='REVIEW',child=?,revision_work=? WHERE parent=?",
                                (child,child,parent))
            else: raise ValueError("unknown repair action")
            self.event(actor,"REWORK_"+action.upper(),parent,
                       {"observedWork":child,"revision":row["revision"]})
            return dict(self.db.execute("SELECT * FROM rework_requests WHERE parent=?",(parent,)).fetchone())
        return self.transaction(run)

    def peer_reviews(self):
        from peer_loop import Loop
        return Loop(connection=self.db)

    def collect_peer_activity(self, sessions=None):
        peer = self.peer_reviews()
        scanned = peer.scan() if sessions is None else peer.scan(sessions)
        self.tick()
        self.sync_rework()
        from handoff_queue import Handoffs
        Handoffs(self).sync()
        return scanned

    def trace(self, logical_work):
        """Return the auditable history for one logical task.

        ``work`` is deliberately an append-only record of model turns.  This
        query makes that implementation detail explicit: observed revision
        turns are grouped under the original logical work rather than being
        presented as newly assigned jobs.
        """
        self.peer_reviews()
        requested_work = logical_work
        root = self.db.execute(
            "SELECT logical_work FROM work_lineage WHERE observed_work=?",
            (logical_work,)).fetchone()
        logical_work = root["logical_work"] if root else logical_work
        if not self.db.execute("SELECT 1 FROM work WHERE id=?", (logical_work,)).fetchone():
            raise ValueError("logical work missing")
        observations = [dict(row) for row in self.db.execute(
            "SELECT observed_work,logical_work,revision FROM work_lineage "
            "WHERE logical_work=? ORDER BY revision,observed_work", (logical_work,))]
        if not any(row["observed_work"] == logical_work for row in observations):
            observations.insert(0, {"observed_work": logical_work,
                                    "logical_work": logical_work, "revision": 0})
        observed_ids = [row["observed_work"] for row in observations]
        if not observed_ids:
            observed_ids = [logical_work]
        marks = ",".join("?" for _ in observed_ids)
        events = [dict(row) for row in self.db.execute(
            f"SELECT * FROM events WHERE job IN ({marks}) ORDER BY id", observed_ids)]
        for event in events:
            event["detail"] = json.loads(event["detail"])
        request = self.db.execute(
            "SELECT * FROM rework_requests WHERE parent=?", (logical_work,)).fetchone()
        return {"requestedWork": requested_work, "logicalWork": logical_work,
                "observations": observations,
                "rework": dict(request) if request else None, "events": events}

    def status(self):
        self.peer_reviews()
        from handoff_queue import Handoffs
        Handoffs(self).sync()
        return {name: [dict(r) for r in self.db.execute(f"SELECT * FROM {name}")]
                for name in ("jobs", "incidents", "outbox", "monitor", "review_assignments", "recovery_leases", "work", "work_lineage", "reviews", "cursors", "rework_requests", "handoffs")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("apply", "tick", "status", "watch", "observe", "trace", "claim-recovery"))
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--command")
    parser.add_argument("--stop-file")
    parser.add_argument("--inbox")
    parser.add_argument("--sessions")
    parser.add_argument("--work")
    parser.add_argument("--actor")
    parser.add_argument("--incident", type=int)
    args = parser.parse_args()
    manager = Manager(args.db)
    if args.action == "apply":
        print(json.dumps(manager.apply(json.loads(Path(args.command).read_text(encoding="utf-8-sig"))),
                         ensure_ascii=True))
    elif args.action == "claim-recovery":
        if not args.actor or args.incident is None:
            parser.error("claim-recovery requires --actor and --incident")
        print(json.dumps(manager.apply({"action":"claim_recovery", "actor":args.actor,
                                        "incident":args.incident}), ensure_ascii=True))
    elif args.action == "trace":
        if not args.work:
            parser.error("trace requires --work")
        print(json.dumps(manager.trace(args.work), ensure_ascii=True, indent=2))
    elif args.action == "watch":
        if not args.stop_file:
            parser.error("watch requires --stop-file")
        while not Path(args.stop_file).exists():
            if args.inbox:
                manager.ingest(args.inbox)
            if args.sessions:
                manager.observe_sessions(args.sessions)
            manager.collect_peer_activity()
            time.sleep(5)
    else:
        if args.action == "observe":
            if not args.sessions:
                parser.error("observe requires --sessions")
            manager.observe_sessions(args.sessions)
        if args.action == "tick":
            manager.tick()
        print(json.dumps(manager.status(), ensure_ascii=True, indent=2))
