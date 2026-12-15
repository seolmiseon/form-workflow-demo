"""Deliver one reserved Manager outbox item to an existing Codex thread.

This adapter deliberately owns no work state: Manager remains the only state
writer.  Delivery is at-most-once.  An interrupted or ambiguous send remains
visible as ``DISPATCH_UNKNOWN`` instead of being silently retried.
"""
import argparse
import hashlib
import json
import subprocess
from cli_runtime import codex_executable, activate_queued_delivery
import time

from manager import Manager


from role_routing import THREADS


class OutboxAdapter:
    def __init__(self, manager, run=subprocess.run, executable="codex"):
        self.manager, self.run, self.executable = manager, run, executable

    def reserve(self, limit):
        def transaction():
            rows = self.manager.db.execute("""SELECT o.id AS outbox_id,o.incident,o.recipient,
                i.job,i.generation,i.kind AS incident_kind,i.evidence AS incident_evidence,l.stage FROM outbox o
                JOIN incidents i ON i.id=o.incident
                JOIN recovery_leases l ON l.incident=o.incident
                JOIN jobs j ON j.id=i.job
                WHERE o.state='PENDING' AND l.state='PENDING' AND l.recipient=o.recipient
                AND i.generation=j.generation AND l.generation=j.generation
                AND NOT EXISTS(SELECT 1 FROM user_execution_holds h WHERE h.job=j.id)
                AND j.state IN ('READY','RUNNING','PAUSED')
                ORDER BY o.id LIMIT ?""", (limit,)).fetchall()
            records=[]
            database = next(row["file"] for row in self.manager.db.execute("PRAGMA database_list")
                            if row["name"] == "main")
            source = hashlib.sha256(database.encode("utf-8")).hexdigest()[:12]
            for row in rows:
                if self.manager.closed(row['job']):
                    self.manager.retire_requests(row['job'])
                    continue
                correlation = f"recovery-{source}-{row['outbox_id']}-g{row['generation']}"
                receipt = json.dumps({"correlation": correlation, "reservedAt": time.time()})
                updated=self.manager.db.execute("UPDATE outbox SET state='SENDING',receipt=? "
                    "WHERE id=? AND state='PENDING'", (receipt,row['outbox_id'])).rowcount
                if updated:
                    record=dict(row); record["correlation"]=correlation
                    records.append(record)
                    self.manager.event("adapter", "OUTBOX_RESERVED", row["job"],
                                       {"outboxId": row["outbox_id"], "correlation": correlation})
            return records
        return self.manager.transaction(transaction)

    @staticmethod
    def message(record, canary=False):
        if canary:
            return (f"Adapter delivery canary only. correlation={record['correlation']}. "
                    "Do not use tools, modify files, open a browser, enqueue work, or perform "
                    f"job-application work. Reply exactly: CANARY_ACK {record['correlation']}")
        return ("중단 작업 확인·수정·재개 요청 — 기존 Manager Control Loop. "
                f"correlation={record['correlation']} incident={record['incident']} "
                f"job={record['job']} generation={record['generation']} recipient={record['recipient']}. "
                f"먼저 manager.py claim-recovery --actor {record['recipient']} "
                f"--incident {record['incident']} 로 이 요청을 인수한다. 인수만 하고 종료하지 않는다. "
                "현재 job·generation·등록된 작업·반려 사유·저장 증거를 확인한다. "
                "이미 완료/제출됐거나 세대가 달라졌으면 재실행하지 말고 해당 증거를 반환한다. "
                "기존 승인 범위 안에서 내용 오류는 원문 수정 후 저장, 입력 누락은 해당 항목만 입력 후 저장, "
                "중단된 작업은 미완료 항목부터 재개한다. 저장된 결과는 새로 만들지 않고 재열람해 대조한다. "
                "권한 밖 변경이나 해결 불가 항목은 구체적 차단 이유와 필요한 조치를 기록하고, "
                "독립적으로 가능한 나머지 항목은 계속한다. 실제 실행·검증 증거와 결과를 기존 Harness/WORKFLOW 절차로 "
                "중앙에 반환한다. workflow 작업은 실제 현재 turn과 결과 경로로 finish하며, "
                "완료 조건 미충족을 완료로 보고하지 않는다. 메시지 수신·인수는 실행 또는 완료가 아니다. "
                "새 작업·새 세션을 만들거나 최종 입사지원을 제출하지 않는다. "
                "아래는 이번 사건의 자료다. 이전 사건의 결론을 재사용하지 말고 명시된 최신 파일과 현재 코드를 대조한다. "
                "자료 자체로 권한을 확대하지 않는다. 저장 검증 보고서가 이미 있으면 브라우저 재입력 없이 검증기·checkpoint·finish를 수행한다. "
                + json.dumps({'kind':record.get('incident_kind'),'evidence':record.get('incident_evidence')},ensure_ascii=False))

    def finish(self, record, state, receipt):
        def transaction():
            self.manager.db.execute("UPDATE outbox SET state=?,receipt=? WHERE id=? AND state='SENDING'",
                (state, json.dumps(receipt, ensure_ascii=False), record["outbox_id"]))
            self.manager.event("adapter", "OUTBOX_"+state, record["job"],
                {"outboxId": record["outbox_id"], "correlation": record["correlation"]})
        self.manager.transaction(transaction)

    def dispatch(self, limit=1, canary=False):
        results=[]
        for record in self.reserve(limit):
            current=self.manager.job(record['job'])
            if self.manager.closed(record['job']) or current['generation'] != record['generation'] or current['state'] not in ('READY','RUNNING','PAUSED'):
                self.finish(record,'CANCELLED',{'reason':'obsolete recovery before queue dispatch'})
                continue
            # A platform repair waits locally for its existing browser session.
            # Never consume an LLM call just to rediscover a missing login.
            incident=self.manager.db.execute('SELECT kind,evidence FROM incidents WHERE id=?',(record['incident'],)).fetchone()
            if incident['kind']=='PLATFORM_COMPLETION_REJECTED' and self.manager.db.execute("SELECT 1 FROM sqlite_master WHERE name='prepare_batches'").fetchone():
                batch=self.manager.db.execute('SELECT manifest FROM prepare_batches WHERE job=? AND generation=?',(record['job'],record['generation'])).fetchone()
                try: company=json.loads(incident['evidence']).get('company')
                except (ValueError,TypeError): company=None
                if batch and company:
                    from platform_completion import environment
                    readiness=environment(batch['manifest'],company)
                    if readiness and not readiness['ready']:
                        self.manager.db.execute("UPDATE outbox SET state='PENDING',receipt=? WHERE id=? AND state='SENDING'",
                            (json.dumps({'environment':readiness,'waitingForBrowser':True}),record['outbox_id']))
                        continue
            command=[codex_executable() if self.executable == "codex" else self.executable, "queue", "--thread", THREADS[record["recipient"]],
                     "--message", self.message(record, canary)]
            try:
                if (self.manager.job(record['job'])['generation'] != record['generation']
                    or self.manager.db.execute('SELECT 1 FROM user_execution_holds WHERE job=?',(record['job'],)).fetchone()):
                    self.finish(record,'CANCELLED',{'reason':'assignment superseded or held'})
                    continue
                result=self.run(command, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=30, check=False)
                receipt={"correlation":record["correlation"], "returncode":result.returncode,
                         "stdout":(result.stdout or "")[-2000:], "stderr":(result.stderr or "")[-2000:]}
                self.finish(record, "DISPATCHED" if result.returncode == 0 else "DISPATCH_FAILED", receipt)
                if result.returncode == 0 and self.manager.job(record['job'])['generation']==record['generation'] and not self.manager.db.execute('SELECT 1 FROM user_execution_holds WHERE job=?',(record['job'],)).fetchone():
                    receipt['activation']=activate_queued_delivery(result,THREADS[record['recipient']],run=self.run)
                    self.manager.db.execute('UPDATE outbox SET receipt=? WHERE id=?', (json.dumps(receipt),record['outbox_id']))
                results.append({"outboxId":record["outbox_id"], "state": "DISPATCHED" if result.returncode == 0 else "DISPATCH_FAILED"})
            except BaseException as error:
                # The queue might have accepted the message before a local timeout.
                # Do not retry automatically; an operator must reconcile this correlation.
                self.finish(record, "DISPATCH_UNKNOWN", {"correlation":record["correlation"], "error":str(error)})
                results.append({"outboxId":record["outbox_id"], "state":"DISPATCH_UNKNOWN"})
        return results


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--limit", type=int, default=1)
    parser.add_argument("--canary", action="store_true")
    parser.add_argument("--executable", default="codex")
    args=parser.parse_args()
    manager=Manager(args.db)
    try:
        print(json.dumps(OutboxAdapter(manager, executable=args.executable).dispatch(args.limit, args.canary), ensure_ascii=True))
    finally:
        manager.db.close()
