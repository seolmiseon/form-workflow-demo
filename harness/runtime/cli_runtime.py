"""Resolve the installed CLI without relying on scheduler PATH inheritance."""
import json,shutil
import re
import subprocess
from pathlib import Path
CONFIG=Path(__file__).with_name('state')/'cli-runtime.json'
def codex_executable():
    if CONFIG.is_file():
        p=Path(json.loads(CONFIG.read_text(encoding='utf-8-sig'))['executable'])
        if not p.is_absolute() or p.name.lower()!='codex.exe' or not p.is_file():
            raise RuntimeError('Configured Codex executable missing; update cli-runtime.json')
        return str(p)
    found=shutil.which('codex')
    if not found:raise RuntimeError('Codex executable unavailable; configure cli-runtime.json')
    return found

def activate_queued_delivery(result, thread, run=subprocess.run):
    """Load the existing desktop thread, never enqueue another message.

    Queue acceptance and desktop activation are not worker execution evidence.
    Activation failure must not cause resend of an already accepted message.
    """
    from role_routing import THREADS
    allowed = THREADS.values()
    match=re.fullmatch(r'Queued message ([0-9a-f-]{36}) for thread ([0-9a-f-]{36})\.', (result.stdout or '').strip())
    if result.returncode != 0 or thread not in allowed or not match or match[2] != thread:
        return {'state':'NOT_ACTIVATED','reason':'no exact successful queue receipt'}
    command=['powershell.exe','-NoProfile','-NonInteractive','-Command',
             "Start-Process -FilePath 'codex://threads/"+thread+"' -WindowStyle Hidden -ErrorAction Stop"]
    try:
        out=run(command,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=15,check=False)
        return {'state':'ACTIVATION_REQUESTED' if out.returncode==0 else 'ACTIVATION_FAILED',
                'queuedId':match[1],'returncode':out.returncode,'detail':(out.stderr or '')[-500:], 'workerStarted':False}
    except Exception as exc:
        return {'state':'ACTIVATION_UNKNOWN','queuedId':match[1],'detail':str(exc),'workerStarted':False}
