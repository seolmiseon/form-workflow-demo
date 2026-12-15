"""Local supervisor, launched by the user's OS scheduler, never by an LLM timer."""
import json, os, subprocess, sys, time
from pathlib import Path
from peer_collector import atomic_write, read_status
ROOT=Path(__file__).resolve().parent
STATE=ROOT/'state'

class RestartBudget:
    def __init__(self, limit=3, window=600):self.limit,self.window,self.times=limit,window,[]
    def permit(self, now):
        self.times=[t for t in self.times if now-t<self.window]
        if len(self.times)>=self.limit:return False
        self.times.append(now);return True

def main():
    STATE.mkdir(exist_ok=True)
    lock=(STATE/'supervisor.lock').open('a+b');lock.seek(0);lock.write(b'0');lock.flush();lock.seek(0)
    import msvcrt
    try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:return
    child=None;budget=RestartBudget();started=time.time()
    def report(state,**kw):atomic_write(STATE/'supervisor-status.json',{'state':state,'pid':os.getpid(),'started':started,'updated':time.time(),**kw})
    try:
        while not (STATE/'supervisor.disabled').exists():
            now=time.time()
            status=read_status(STATE/'peer-collector-status.json') or {}
            if child is not None and child.poll() is None:
                age=now-status.get('updated',0)
                # Only ever terminate a child we created, never a PID from disk.
                if now-child_started>90 and (status.get('pid')!=child.pid or age>60):
                    child.terminate();child.wait(timeout=15);report('restarting',reason='owned child heartbeat expired')
                else:report('running',collectorPid=child.pid,collectorState=status.get('state'));time.sleep(5);continue
            # Respect an externally started live collector, don't fight its lock.
            if now-status.get('updated',0)<15 and status.get('state')=='running':
                report('external_collector_observed',collectorPid=status.get('pid'));time.sleep(5);continue
            if not budget.permit(now):
                report('cooldown',reason='3 starts in 10 minutes; no model calls');time.sleep(10);continue
            with (STATE/'supervised-collector.stdout.log').open('ab') as out, (STATE/'supervised-collector.stderr.log').open('ab') as err:
                child=subprocess.Popen([sys.executable,str(ROOT/'peer_collector.py')],cwd=ROOT,stdout=out,stderr=err,
                    creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            child_started=now;report('starting',collectorPid=child.pid);time.sleep(5)
        report('disabled')
    finally:
        if child is not None and child.poll() is None:child.terminate();child.wait(timeout=15)
        lock.close()
if __name__=='__main__':main()
