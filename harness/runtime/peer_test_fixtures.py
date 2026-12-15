"""Explicit workflow fixtures for legacy queue/rework unit tests.

Only tests import this helper. Production Loop never creates assignments implicitly.
Boundary integration tests use the unwrapped production class.
"""
import json
import time
from peer_loop import PEERS

def scoped_fixture(loop):
    db=loop.db
    db.executescript("""
    CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,owner TEXT,state TEXT,resource TEXT,dependency TEXT,deadline REAL,generation INTEGER DEFAULT 1,progress TEXT,artifact TEXT,digest TEXT);
    CREATE TABLE IF NOT EXISTS workflow_plans(id TEXT PRIMARY KEY,body TEXT);
    CREATE TABLE IF NOT EXISTS workflow_stages(job TEXT PRIMARY KEY,plan TEXT,ordinal INTEGER,spec TEXT,work TEXT,version TEXT,files TEXT,started REAL);
    CREATE TABLE IF NOT EXISTS workflow_results(job TEXT,generation INTEGER,actor TEXT,turn TEXT,files TEXT,PRIMARY KEY(job,generation));
    CREATE TABLE IF NOT EXISTS workflow_delivery(job TEXT,generation INTEGER,recipient TEXT,purpose TEXT,state TEXT,receipt TEXT,PRIMARY KEY(job,generation,recipient,purpose));
    """)
    enqueue=loop.enqueue
    original_next=loop.next
    def seed(actor,turn,work=None):
        job='fixture:'+actor+':'+turn
        db.execute("INSERT OR IGNORE INTO workflow_plans VALUES(?,?)",(job,'{}'))
        db.execute("INSERT OR IGNORE INTO jobs(id,owner,state,resource,deadline,generation) VALUES(?,?,'RUNNING','fixture',?,1)",(job,actor,time.time()+99999))
        db.execute("INSERT OR IGNORE INTO workflow_stages(job,plan,ordinal,spec,started) VALUES(?,?,0,'{}',?)",(job,job,time.time()))
        db.execute("INSERT OR IGNORE INTO workflow_results VALUES(?,1,?,?,'[]')",(job,actor,turn))
        if work:
            version=db.execute('SELECT version FROM work WHERE id=?',(work,)).fetchone()[0]
            db.execute("UPDATE jobs SET state='REVIEW' WHERE id=?",(job,))
            db.execute('UPDATE workflow_stages SET work=?,version=? WHERE job=?',(work,version,job))
            for peer in PEERS:
                if peer!=actor: db.execute("INSERT OR IGNORE INTO workflow_delivery VALUES(?,1,?,'review','DISPATCHED','fixture')",(job,peer))
    def add(actor,turn,calls):
        seed(actor,turn)
        # Idempotent fixture calls restore the collection phase.
        db.execute("UPDATE jobs SET state='RUNNING' WHERE id=?",('fixture:'+actor+':'+turn,))
        work=enqueue(actor,turn,calls)
        if work: seed(actor,turn,work)
        return work
    def claim(actor,turn,work=None):
        if work is None:
            row=db.execute("SELECT work FROM review_runs WHERE actor=? AND requested_turn=? AND work IS NOT NULL ORDER BY id DESC LIMIT 1",(actor,turn)).fetchone()
            if not row: row=db.execute("SELECT work FROM reviews WHERE reviewer=? AND state='PENDING' ORDER BY rowid LIMIT 1",(actor,)).fetchone()
            work=row[0] if row else None
        return original_next(actor,turn,work)
    loop.enqueue=add
    loop.next=claim
    loop.fixture_seed=seed
    return loop
