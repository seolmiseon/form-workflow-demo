"""Shared routing for the registered desktop role chats."""
import json
import os
from pathlib import Path
from uuid import UUID

SESSION_ROOT = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
route_file = Path(__file__).with_name('role-sessions.json')
if not route_file.exists():
    route_file = route_file.with_name('demo-routes.example')
routes = json.loads(route_file.read_bytes())
PEERS = {}
THREADS = {}
for role, relative in routes.items():
    session = (SESSION_ROOT / relative).resolve()
    session.relative_to(SESSION_ROOT.resolve())
    thread = str(UUID(session.stem[-36:]))
    if session.suffix != ".jsonl" or thread in THREADS.values():
        raise ValueError("Invalid role session routing")
    PEERS[role] = session
    THREADS[role] = thread
