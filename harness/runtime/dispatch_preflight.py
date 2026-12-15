"""Probe CLI initialization without addressing a real worker."""
import json
import subprocess
from cli_runtime import codex_executable
PROBE_THREAD = '308e9cd8-4477-5b37-a4e1-ce29fb767b41'
def probe(run=subprocess.run):
    try:
        executable=codex_executable()
    except Exception as exc:
        return {'ready':False,'category':'CLI_CONFIGURATION_FAILED','detail':str(exc),'workerStarted':False}
    try:
        result=run([executable,'queue','--thread',PROBE_THREAD,'--message','Dispatcher preflight: nonexistent target; do not enqueue.'],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=30,check=False)
    except Exception as exc:
        return {'ready':False,'category':'PROBE_UNKNOWN','detail':str(exc)}
    error=result.stderr or ''
    ready=result.returncode!=0 and ('no rollout found for thread id '+PROBE_THREAD) in error
    category='CLI_READY_TARGET_REJECTED' if ready else ('RUNTIME_DB_ACCESS_FAILED' if 'failed to initialize state database' in error else 'PROBE_UNEXPECTED_RESPONSE')
    return {'ready':ready,'category':category,'returncode':result.returncode,'detail':error[-2000:],'workerStarted':False}
if __name__=='__main__':
    result=probe();print(json.dumps(result,ensure_ascii=False));raise SystemExit(0 if result['ready'] else 1)
