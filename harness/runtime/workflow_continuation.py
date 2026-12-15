"""Resume an authorized role-chain stage when its owner ends a turn early."""
import time

from batch_continuation import latest_turn
from peer_loop import PEERS


class WorkflowContinuation:
    def __init__(self, manager):
        self.m, self.db = manager, manager.db

    def detect(self, sessions=PEERS, now=None, grace=0):
        now = time.time() if now is None else now
        reserved = []
        rows = self.db.execute("""SELECT j.id,j.owner,j.generation,s.started,s.spec
          FROM jobs j JOIN workflow_stages s ON s.job=j.id
          JOIN workflow_plans p ON p.id=s.plan
          WHERE j.state='RUNNING' AND json_extract(p.body,'$.reviewPolicy')='role-chain'
            AND json_extract(s.spec,'$.kind')<>'prepare'
            AND NOT EXISTS(SELECT 1 FROM workflow_results r
              WHERE r.job=j.id AND r.generation=j.generation)
            AND NOT EXISTS(SELECT 1 FROM user_execution_holds h WHERE h.job=j.id)""").fetchall()
        for row in rows:
            if self.m.closed(row['id']):
                continue
            try:
                last = latest_turn(sessions[row['owner']])
            except (OSError, KeyError):
                continue
            if (not last or last['state'] != 'task_complete' or
                    last['at'] < (row['started'] or now) or
                    (grace > 0 and now-last['at'] < grace)):
                continue
            if self.db.execute("""SELECT 1 FROM recovery_leases
              WHERE job=? AND generation=? AND state IN ('PENDING','LEASED','BLOCKED')""",
              (row['id'],row['generation'])).fetchone():
                continue

            def reserve():
                current = self.m.job(row['id'])
                if current['state'] != 'RUNNING' or current['generation'] != row['generation']:
                    return False
                inserted = self.db.execute("""INSERT OR IGNORE INTO workflow_delivery
                  VALUES(?,?,?,'continue','PENDING',NULL)""",
                  (row['id'],row['generation'],row['owner'])).rowcount == 1
                if inserted:
                    self.m.event('controller','WORKFLOW_EARLY_EXIT',row['id'],{
                        'generation':row['generation'],'endedTurn':last['turn'],
                        'owner':row['owner'],'action':'registered continuation'})
                return inserted
            if self.m.transaction(reserve):
                reserved.append({'job':row['id'],'generation':row['generation'],
                                 'owner':row['owner'],'endedTurn':last['turn']})
        return reserved
