"""Independent completed-turn collector; app heartbeats consume reviews.

The status record is deliberately conservative: only a fresh ``running`` record
whose PID is still present is live. A record on disk is not a liveness claim.
"""
import argparse
import hashlib
import json
import os
import signal
import time
from pathlib import Path
from peer_loop import ROOT
from manager import Manager
from outbox_adapter import OutboxAdapter


STATUS_NAME = "peer-collector-status.json"

def runtime_fingerprint():
    from role_routing import route_file
    names=('peer_collector.py','peer_loop.py','workflow.py','workflow_continuation.py','manager.py','outbox_adapter.py','dispatch_preflight.py','batch_continuation.py','platform_completion.py','cli_runtime.py','role_routing.py',route_file.name,'workflow_entry.py','workflow_status.py')
    return {name: hashlib.sha256((Path(__file__).parent/name).read_bytes()).hexdigest() for name in names}



def atomic_write(path, value):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def windows_pid_alive(pid):
    """Read process state without sending a signal (Windows has no signal 0)."""
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    still_active = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        # Access denied is deliberately "not verified", never a liveness pass.
        return False
    try:
        exit_code = wintypes.DWORD()
        return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))) and exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid):
    """Return whether the OS exposes a running PID, without modifying it."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        return windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def status_is_live(status, now=None, max_age=15, expected_pid=None, alive=pid_alive):
    """Validate status without trusting its presence or its PID field."""
    if not isinstance(status, dict) or status.get("state") != "running":
        return False
    pid, updated = status.get("pid"), status.get("updated")
    if expected_pid is not None and pid != expected_pid:
        return False
    if not isinstance(updated, (int, float)):
        return False
    age = (now if now is not None else time.time()) - updated
    if age < 0 or age > max_age:
        return False
    return alive(pid)


def read_status(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def tick(manager):
    # This is deliberately a fact-only clock check.  ``Manager.tick`` records
    # an expired deadline as an incident and preserves the one recovery lease;
    # it does not declare the worker's result failed.  The assigned peer still
    # performs the independent inspection/repair.
    manager.tick()
    scanned = manager.collect_peer_activity()
    from workflow_continuation import WorkflowContinuation
    continuations = WorkflowContinuation(manager).detect()
    # Reconciliation includes the existing workflow dispatcher. Detect first
    # so a continuation reserved from this scan is delivered in this tick.
    manager.reconcile_workflows()
    # Collector still makes no recovery decision.  Manager has already created
    # the one permitted lease; this is only the non-LLM courier for its
    # PENDING outbox record.
    dispatched = OutboxAdapter(manager).dispatch(limit=1)
    from batch_continuation import Continuation
    continued = Continuation(manager).tick()
    counts = dict(manager.db.execute("SELECT state,COUNT(*) FROM reviews GROUP BY state").fetchall())
    jobs = [dict(row) for row in manager.db.execute("SELECT j.id,j.owner,j.state,j.generation FROM jobs j JOIN workflow_stages s ON s.job=j.id")]
    return {"scanned": scanned, "reviews": counts, "dispatched": dispatched,
            "workflowContinuations": continuations, "continued": continued,
            "workflowJobs": jobs}


def lock_file(state):
    lock = (state / "peer-collector.lock").open("a+b")
    lock.seek(0)
    lock.write(b"0")
    lock.flush()
    lock.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return lock


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--status-file")
    args = parser.parse_args(argv)
    state = ROOT / "state"
    state.mkdir(exist_ok=True)
    status_path = Path(args.status_file) if args.status_file else state / STATUS_NAME
    started, pid, owns_lock = time.time(), os.getpid(), False
    loaded_runtime = runtime_fingerprint()
    loaded_peer_sha256 = hashlib.sha256((ROOT / 'peer_loop.py').read_bytes()).hexdigest()
    terminal_state, terminal_detail = "stopped", {}

    def report(state_name, **detail):
        challenge=read_status(state / 'collector-challenge.json') or {}
        if time.time()-challenge.get('at',0) < 15:
            detail['challengeAck']=challenge.get('nonce')
        atomic_write(status_path, {
            "pid": pid, "started": started, "updated": time.time(),
            "state": state_name, **detail,
            "peerLoopSha256": loaded_peer_sha256,
            "database": str((ROOT / "state" / "loop.sqlite3").resolve()),
            "runtimeHashes": loaded_runtime,
        })

    try:
        try:
            lock = lock_file(state)
        except OSError as exc:
            # Do not overwrite the status of a collector that owns the lock.
            raise SystemExit("collector already running or lock unavailable: " + repr(exc))
        owns_lock = True
        report("starting")
        from dispatch_preflight import probe
        readiness = probe()
        if not readiness['ready']:
            terminal_state, terminal_detail = 'blocked', {'dispatchPreflight': readiness}
            raise SystemExit('dispatcher environment is not ready: '+readiness['category'])
        manager = Manager()
        stop_requested = False
        last_detail = {}

        def request_stop(*_):
            nonlocal stop_requested
            stop_requested = True

        signal.signal(signal.SIGINT, request_stop)
        signal.signal(signal.SIGTERM, request_stop)
        while not stop_requested:
            request=read_status(state / 'collector-stop-request.json') or {}
            if request.get('pid')==pid and request.get('started')==started and request.get('reason'):
                terminal_detail={'stopRequest':request}
                break
            try:
                last_detail = tick(manager)
                report("running", **last_detail)
            except Exception as exc:
                error_detail = {"error": repr(exc)}
                report("degraded", **error_detail)
                # --once is commonly used by a supervisor health check. Keep
                # the failed tick visible after that process exits.
                if args.once:
                    terminal_state, terminal_detail = "degraded", error_detail
            if args.once:
                break
            time.sleep(max(1, args.interval))
    except BaseException as exc:
        if owns_lock and not isinstance(exc, (KeyboardInterrupt, SystemExit)):
            terminal_state, terminal_detail = "failed", {"error": repr(exc)}
        raise
    finally:
        # SIGKILL/power loss cannot execute this block; callers must also use
        # status_is_live(), which rejects stale records and dead PIDs.
        if owns_lock:
            try:
                detail = terminal_detail if terminal_detail else locals().get("last_detail", {})
                report(terminal_state, **detail)
            except OSError:
                pass
        if "lock" in locals():
            lock.close()


if __name__=='__main__': main()
