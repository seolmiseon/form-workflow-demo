"""Read the host collector's bounded status snapshot; never open SQLite."""
import json
import time
from pathlib import Path

def read_snapshot(db, job=None, now=None, max_age=30):
    db = Path(db).resolve()
    status = json.loads((db.parent / 'peer-collector-status.json').read_text(encoding='utf-8'))
    stamp = status.get('updated')
    if not isinstance(stamp, (int, float)):
        raise ValueError('missing observation time')
    age = (time.time() if now is None else now) - stamp
    if status.get('state') != 'running' or not 0 <= age <= max_age:
        raise ValueError('collector snapshot stale or not running; do not infer completion')
    if Path(status.get('database', '')).resolve() != db:
        raise ValueError('snapshot database mismatch')
    jobs = status.get('workflowJobs')
    if not isinstance(jobs, list):
        raise ValueError('collector has not published workflow status; restart updated collector')
    selected = [j for j in jobs if job is None or j.get('id') == job]
    if job and not selected:
        raise ValueError('job not present in snapshot')
    return {'source':'collector-snapshot','observedAt':stamp,'jobs':selected}
