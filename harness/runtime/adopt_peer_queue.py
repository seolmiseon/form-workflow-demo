"""One-time atomic queue adoption; legacy writes fail after commit."""
import sqlite3
from pathlib import Path
from manager import Manager, DEFAULT_DB
TABLES=('cursors','calls','review_turns','review_runs','turn_starts','turn_purposes','work','reviews')

def migrate(source, target):
    m=Manager(target);m.peer_reviews();m.db.close()
    old=sqlite3.connect(source,isolation_level=None,timeout=20)
    old.execute('ATTACH DATABASE ? AS canonical',(str(target),))
    old.execute('BEGIN IMMEDIATE')
    try:
        for table in TABLES:
            existing=old.execute(f'SELECT COUNT(*) FROM canonical.{table}').fetchone()[0]
            if table=='cursors':
                for actor,offset in old.execute('SELECT actor,offset FROM main.cursors').fetchall():
                    old.execute('INSERT INTO canonical.cursors(actor,offset,updated) VALUES(?,?,NULL) ON CONFLICT(actor) DO UPDATE SET offset=MIN(offset,excluded.offset),updated=NULL',(actor,offset))
            elif table=='review_turns':
                old.execute('INSERT OR IGNORE INTO canonical.review_turns SELECT * FROM main.review_turns')
            elif existing:
                # A rerun is safe only if every legacy row is already preserved.
                missing=old.execute(f'SELECT * FROM main.{table} EXCEPT SELECT * FROM canonical.{table}').fetchall()
                if missing: raise ValueError('nonempty destination differs: '+table)
            else:
                old.execute(f'INSERT INTO canonical.{table} SELECT * FROM main.{table}')
            for op in ('INSERT','UPDATE','DELETE'):
                old.execute(f"CREATE TRIGGER IF NOT EXISTS retired_{table}_{op} BEFORE {op} ON main.{table} BEGIN SELECT RAISE(ABORT,'queue migrated; reopen via manager'); END")
        old.execute("INSERT INTO canonical.events(at,actor,kind,job,detail) VALUES(strftime('%s','now'),'system','PEER_QUEUE_ADOPTED',NULL,?)",(str(source),))
        old.execute('COMMIT')
    except BaseException:
        old.execute('ROLLBACK');raise
    finally: old.close()

if __name__=='__main__':
    source=DEFAULT_DB.with_name('peer-loop.db')
    backup=source.with_name('peer-loop.before-adoption.sqlite3')
    if not backup.exists():
        with sqlite3.connect(source) as src, sqlite3.connect(backup) as dst: src.backup(dst)
    migrate(source,DEFAULT_DB)
    print('ADOPTED; legacy writes blocked; completion not promoted')
