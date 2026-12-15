"""Read the actual active native turn. Never infer it from a chat ID or work row."""
import argparse
import json
from pathlib import Path
from peer_loop import PEERS
from outbox_adapter import THREADS

def active_turn(rows):
    active = None
    for row in rows:
        p = row.get('payload', {})
        if row.get('type') == 'event_msg' and p.get('type') == 'task_started':
            active = p.get('turn_id')
        elif row.get('type') == 'event_msg' and p.get('type') in ('task_complete', 'task_aborted'):
            if p.get('turn_id') == active:
                active = None
    if not active or active in THREADS.values():
        raise ValueError('No active native execution turn; do not use a chat ID or a historical turn')
    return active

def read_rows(path):
    with Path(path).open(encoding='utf-8') as stream:
        for line in stream:
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue  # An actively appended final line is not evidence.

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--actor', required=True, choices=THREADS)
    args = parser.parse_args()
    print(json.dumps({'actor': args.actor, 'thread': THREADS[args.actor],
                      'turn': active_turn(read_rows(PEERS[args.actor])),
                      'source': str(PEERS[args.actor])}))
