"""Symmetric peer review queue. Opinions are not browser-completion proofs.

Trusted local callers only. Each peer consumes its own queue through an app
heartbeat. No central-only dispatcher, arbitrary shell command, or model API.
"""
import argparse
from datetime import datetime
import hashlib
import json
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MAX_CURSOR_GAP_SECONDS = 60
from role_routing import PEERS
REVIEWERS = ("central", "sol", "terra")


def row_time(row):
    """Return an observed JSONL timestamp as epoch seconds, or None."""
    value = row.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class Loop:
    def __init__(self, db=ROOT/"state"/"loop.sqlite3", connection=None):
        Path(db).parent.mkdir(parents=True, exist_ok=True)
        self.db = connection if connection is not None else sqlite3.connect(db, isolation_level=None, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS cursors(actor TEXT PRIMARY KEY, offset INTEGER NOT NULL,
            updated REAL);
        CREATE TABLE IF NOT EXISTS calls(actor TEXT, turn TEXT, call TEXT, body TEXT,
            PRIMARY KEY(actor,turn,call));
        CREATE TABLE IF NOT EXISTS review_turns(actor TEXT, turn TEXT, PRIMARY KEY(actor,turn));
        CREATE TABLE IF NOT EXISTS turn_purposes(actor TEXT, turn TEXT,
            purpose TEXT NOT NULL CHECK(purpose IN ('maintenance','execution')),
            reason TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(actor,turn));
        CREATE TABLE IF NOT EXISTS review_runs(id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor TEXT NOT NULL, requested_turn TEXT NOT NULL, work TEXT, created REAL NOT NULL,
            observed_turn TEXT);
        CREATE TABLE IF NOT EXISTS turn_starts(actor TEXT, turn TEXT, started REAL NOT NULL,
            PRIMARY KEY(actor,turn));
        CREATE TABLE IF NOT EXISTS work(id TEXT PRIMARY KEY, actor TEXT, turn TEXT,
            version TEXT, evidence TEXT, state TEXT DEFAULT 'WAITING_REVIEWS', created REAL);
        CREATE TABLE IF NOT EXISTS reviews(work TEXT, reviewer TEXT, state TEXT DEFAULT 'PENDING',
            claimed REAL, verdict TEXT, evidence TEXT, PRIMARY KEY(work,reviewer));
        """)
        cursor_columns={r["name"] for r in self.db.execute("PRAGMA table_info(cursors)")}
        if "updated" not in cursor_columns:
            # Legacy offset-only cursors cannot establish a safe continuity
            # window.  The next scan will rebaseline them rather than replay
            # an unknown gap as fresh work.
            self.db.execute("ALTER TABLE cursors ADD COLUMN updated REAL")

    def tx(self, fn):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            r=fn(); self.db.execute("COMMIT"); return r
        except BaseException:
            self.db.execute("ROLLBACK"); raise

    def event(self, actor, kind, work, detail):
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone():
            self.db.execute("INSERT INTO events(at,actor,kind,job,detail) VALUES(?,?,?,?,?)",
                (time.time(),actor,kind,work,json.dumps(detail,ensure_ascii=False)))

    def mark_turn(self, actor, turn, purpose, reason):
        """Declare whether a turn is maintenance or real execution."""
        if actor not in PEERS or not turn or purpose not in ('maintenance','execution'):
            raise ValueError("known actor, turn, and supported purpose required")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("turn purpose reason required")
        def run():
            existing=self.db.execute("SELECT purpose FROM turn_purposes WHERE actor=? AND turn=?",
                                     (actor,turn)).fetchone()
            if existing and existing['purpose'] not in (purpose, 'maintenance'):
                raise ValueError("turn purpose cannot change from execution")
            self.db.execute("""INSERT INTO turn_purposes(actor,turn,purpose,reason,created)
                VALUES(?,?,?,?,?) ON CONFLICT(actor,turn) DO UPDATE SET
                purpose=excluded.purpose,reason=excluded.reason""",
                (actor,turn,purpose,reason.strip(),time.time()))
            self.event(actor,"PEER_TURN_"+purpose.upper(),None,{"turn":turn,"reason":reason.strip()})
        return self.tx(run)

    def enqueue(self, actor, turn, calls):
        if actor not in PEERS or not calls:
            raise ValueError("known executor and actual tool records required")
        if self.db.execute("SELECT 1 FROM review_turns WHERE actor=? AND turn=?", (actor,turn)).fetchone():
            return None
        purpose=self.db.execute("SELECT purpose,reason FROM turn_purposes WHERE actor=? AND turn=?",
                                (actor,turn)).fetchone()
        if purpose and purpose['purpose']=='maintenance':
            self.event(actor,"PEER_MAINTENANCE_SKIPPED",None,
                       {"turn":turn,"reason":purpose['reason']})
            return None
        # A tool-bearing conversation is not a business task. Only finish's
        # immutable, current-generation intent authorizes collection.
        tables={r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'workflow_results','workflow_stages','workflow_plans','jobs'} <= tables:
            return None
        scopes=self.db.execute("""SELECT p.body FROM workflow_results r
          JOIN jobs j ON j.id=r.job AND j.generation=r.generation
          JOIN workflow_stages s ON s.job=j.id
          JOIN workflow_plans p ON p.id=s.plan
          WHERE r.actor=? AND r.turn=? AND j.owner=r.actor AND j.state='RUNNING'""",
          (actor,turn)).fetchall()
        if len(scopes)!=1:
            return None
        role_chain=json.loads(scopes[0]['body']).get('reviewPolicy')=='role-chain'
        body=json.dumps(calls,sort_keys=True,ensure_ascii=False)
        version=hashlib.sha256(body.encode()).hexdigest()
        ident=hashlib.sha256(f"{actor}:{turn}:{version}".encode()).hexdigest()
        self.db.execute("INSERT OR IGNORE INTO work(id,actor,turn,version,evidence,created) VALUES(?,?,?,?,?,?)",
                        (ident,actor,turn,version,body,time.time()))
        for peer in REVIEWERS:
            if peer != actor and not role_chain:
                self.db.execute("INSERT OR IGNORE INTO reviews(work,reviewer) VALUES(?,?)",(ident,peer))
        self.event(actor,"PEER_WORK_OBSERVED",ident,{"version":version})
        return ident

    def require_review_scope(self, actor, work):
        if not work:
            raise ValueError('exact workflow-assigned work required; unscoped polling disabled')
        tables={r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'workflow_stages','workflow_results','workflow_plans','workflow_delivery','jobs'} <= tables:
            raise ValueError('active workflow review assignment required')
        rows=self.db.execute("""SELECT p.body FROM workflow_stages s
          JOIN jobs j ON j.id=s.job
          JOIN workflow_plans p ON p.id=s.plan
          JOIN work w ON w.id=s.work AND w.version=s.version AND w.actor=j.owner
          JOIN workflow_results r ON r.job=j.id AND r.generation=j.generation
            AND r.actor=w.actor AND r.turn=w.turn
          JOIN workflow_delivery d ON d.job=j.id AND d.generation=j.generation
          WHERE s.work=? AND j.state='REVIEW' AND d.recipient=?
            AND d.purpose='review' AND j.owner<>?""",(work,actor,actor)).fetchall()
        if len(rows)!=1 or json.loads(rows[0]['body']).get('reviewPolicy')=='role-chain':
            raise ValueError('work is not an active workflow peer-review assignment')

    def scan(self, sessions=PEERS):
        def run():
            counts={}
            now=time.time()
            for actor,path in sessions.items():
                path=Path(path)
                size=path.stat().st_size
                cur=self.db.execute("SELECT offset,updated FROM cursors WHERE actor=?",(actor,)).fetchone()
                if cur is None:
                    # Do not replay months of historical work on installation.
                    self.db.execute("INSERT INTO cursors(actor,offset,updated) VALUES(?,?,?)",(actor,size,now))
                    counts[actor]="BASELINED"; continue
                # A stopped collector cannot safely distinguish a genuine new
                # execution from accumulated historical turns.  Preserve the
                # logs, but rebaseline the cursor instead of growing a peer
                # review backlog from the outage window.
                if cur["updated"] is None or now-float(cur["updated"]) > MAX_CURSOR_GAP_SECONDS:
                    self.db.execute("UPDATE cursors SET offset=?,updated=? WHERE actor=?",(size,now,actor))
                    self.event(actor,"PEER_CURSOR_REBASELINED",None,
                               {"previousOffset":cur["offset"],"newOffset":size})
                    counts[actor]="REBASELINED"; continue
                if size < cur["offset"]:
                    raise ValueError("session truncated; manual rebind required")
                with path.open("rb") as f:
                    f.seek(cur["offset"]); raw=f.read(4*1024*1024)
                    # A single compaction record can exceed the chunk size.
                    # Finish that record so the cursor cannot stay on it forever.
                    if raw and b"\n" not in raw:
                        raw += f.readline()
                end=raw.rfind(b"\n")+1
                for line in raw[:end].splitlines():
                    try: row=json.loads(line)
                    except ValueError: continue
                    p=row.get("payload",{})
                    kind=p.get("type")
                    if row.get("type")=="response_item" and kind=="message" and p.get("role")=="user":
                        turn=p.get("internal_chat_message_metadata_passthrough",{}).get("turn_id")
                        content=p.get("content",[])
                        text="".join(block.get("text","") for block in content
                                     if isinstance(block,dict) and isinstance(block.get("text"),str))
                        # A scheduler heartbeat is maintenance by default.  A
                        # heartbeat that changes an artifact must explicitly
                        # promote itself to execution before it completes.
                        if turn and "<heartbeat>" in text and "<automation_id>" in text:
                            self.db.execute("""INSERT OR IGNORE INTO turn_purposes
                                (actor,turn,purpose,reason,created) VALUES(?,?,?,?,?)""",
                                (actor,turn,"maintenance","scheduled heartbeat",time.time()))
                    if row.get("type")=="event_msg" and kind=="task_started":
                        turn=p.get("turn_id")
                        started=p.get("started_at")
                        if turn and isinstance(started,(int,float)):
                            self.db.execute("INSERT OR IGNORE INTO turn_starts VALUES(?,?,?)",
                                (actor,turn,float(started)))
                    if row.get("type")=="response_item" and kind in ("function_call","custom_tool_call"):
                        turn=p.get("internal_chat_message_metadata_passthrough",{}).get("turn_id")
                        if not turn or not p.get("call_id"): continue
                        content=p.get("arguments",p.get("input",""))
                        observed=row_time(row)
                        if observed is not None:
                            self.db.execute("INSERT OR IGNORE INTO turn_starts VALUES(?,?,?)",
                                (actor,turn,observed))
                        record=dict(callId=p["call_id"],tool=p.get("name"),
                            timestamp=row.get("timestamp"),input=content[:6000],
                            inputSha256=hashlib.sha256(content.encode()).hexdigest())
                        self.db.execute("INSERT OR IGNORE INTO calls VALUES(?,?,?,?)",
                            (actor,turn,p["call_id"],json.dumps(record,ensure_ascii=False)))
                    if row.get("type")=="event_msg" and kind=="task_complete":
                        turn=p.get("turn_id")
                        completed=p.get("completed_at")
                        if not isinstance(completed,(int,float)):
                            completed=row_time(row)
                        start=self.db.execute(
                            "SELECT started FROM turn_starts WHERE actor=? AND turn=?",
                            (actor,turn)).fetchone()
                        if start and completed is not None:
                            lower=float(start["started"])
                            upper=float(completed)
                            assigned=self.db.execute("""SELECT 1 FROM review_runs
                              WHERE actor=? AND created BETWEEN ? AND ? LIMIT 1""",
                              (actor,lower,upper)).fetchone()
                            if assigned:
                                self.db.execute("INSERT OR IGNORE INTO review_turns VALUES(?,?)",
                                    (actor,turn))
                                self.db.execute("""UPDATE review_runs SET observed_turn=?
                                  WHERE actor=? AND observed_turn IS NULL
                                    AND created BETWEEN ? AND ?""",
                                  (turn,actor,lower,upper))
                        calls=[json.loads(r["body"]) for r in self.db.execute(
                            "SELECT body FROM calls WHERE actor=? AND turn=? ORDER BY call",(actor,turn))]
                        if calls: self.enqueue(actor,turn,calls)
                self.db.execute("UPDATE cursors SET offset=?,updated=? WHERE actor=?",(cur["offset"]+end,now,actor))
                counts[actor]=end
            return counts
        return self.tx(run)

    def next(self, actor, turn, work=None):
        if actor not in REVIEWERS or not turn: raise ValueError("reviewer/current turn required")
        def run():
            self.require_review_scope(actor,work)
            # Repeated polling in one model turn resumes the existing claim.
            existing=self.db.execute("""SELECT w.*,r.state AS review_state FROM review_runs rr
              JOIN work w ON w.id=rr.work JOIN reviews r ON r.work=w.id AND r.reviewer=rr.actor
              WHERE rr.actor=? AND rr.requested_turn=? AND rr.work IS NOT NULL
              ORDER BY rr.id DESC LIMIT 1""",(actor,turn)).fetchone()
            if existing:
                if work and existing['id'] != work:
                    raise ValueError('turn already assigned a different review')
                return dict(existing)
            row=self.db.execute("""SELECT w.*,r.state AS review_state FROM reviews r JOIN work w
              ON w.id=r.work WHERE r.reviewer=? AND r.state='PENDING' AND (? IS NULL OR w.id=?)
              ORDER BY w.created LIMIT 1""",(actor,work,work)).fetchone()
            if row:
                self.db.execute("""INSERT INTO review_runs(actor,requested_turn,work,created)
                  VALUES(?,?,?,?)""",(actor,turn,row['id'],time.time()))
                self.db.execute("UPDATE reviews SET state='CLAIMED',claimed=COALESCE(claimed,?) WHERE work=? AND reviewer=?",
                                (time.time(),row["id"],actor))
                self.event(actor,"PEER_REVIEW_CLAIMED",row["id"],{"turn":turn})
            return dict(row) if row else None
        return self.tx(run)

    def verdict(self, actor, work, version, verdict, evidence):
        if verdict not in ("PASS","REVISE","BLOCKED") or not isinstance(evidence,dict):
            raise ValueError("structured independent review required")
        if not evidence.get("checked") or not evidence.get("reason"):
            raise ValueError("checked references and reasoning required")
        def run():
            self.require_review_scope(actor,work)
            row=self.db.execute("SELECT * FROM work WHERE id=?",(work,)).fetchone()
            review=self.db.execute("SELECT state FROM reviews WHERE work=? AND reviewer=?",(work,actor)).fetchone()
            if not row or row["actor"]==actor or row["version"]!=version or not review or review["state"]!="CLAIMED":
                raise ValueError("owner/stale/unclaimed review")
            self.db.execute("UPDATE reviews SET state='REVIEWED',verdict=?,evidence=? WHERE work=? AND reviewer=?",
                            (verdict,json.dumps(evidence,ensure_ascii=False),work,actor))
            results=[r["verdict"] for r in self.db.execute("SELECT verdict FROM reviews WHERE work=?",(work,))]
            state="WAITING_REVIEWS"
            if len(results)==2 and all(results):
                state="PEER_REVIEW_ACCEPTED" if results==["PASS","PASS"] else (
                    "REWORK" if results==["REVISE","REVISE"] else "REVIEW_CONFLICT")
            self.db.execute("UPDATE work SET state=? WHERE id=?",(state,work))
            self.event(actor,"PEER_REVIEW_RECORDED",work,{"version":version,"verdict":verdict,"state":state})
            return state
        return self.tx(run)

    def status(self):
        return {table:[dict(r) for r in self.db.execute("SELECT * FROM "+table)]
                for table in ("work","reviews","cursors")}


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("action",choices=["scan","next","verdict","status","mark-turn"])
    p.add_argument("--db",default=str(ROOT/"state"/"loop.sqlite3"))
    p.add_argument("--actor");p.add_argument("--turn");p.add_argument("--file");p.add_argument("--work")
    p.add_argument("--purpose",choices=("maintenance","execution"));p.add_argument("--reason")
    a=p.parse_args()
    from manager import Manager
    manager=Manager(a.db);loop=manager.peer_reviews()
    if a.action=="scan": result=loop.scan()
    elif a.action=="next": result=loop.next(a.actor,a.turn,a.work)
    elif a.action=="mark-turn": result=loop.mark_turn(a.actor,a.turn,a.purpose,a.reason)
    elif a.action=="verdict":
        record=json.loads(Path(a.file).read_text(encoding="utf-8-sig"))
        result=loop.verdict(a.actor,record["work"],record["version"],record["verdict"],record["evidence"])
    else: result=loop.status()
    from handoff_queue import Handoffs
    handoffs = Handoffs(manager)
    handoffs.sync()
    if a.actor:
        result = {"reviewResult": result, "pendingHandoffs": handoffs.pending(a.actor)}
    print(json.dumps(result,ensure_ascii=True,indent=2))
