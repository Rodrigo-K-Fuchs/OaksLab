"""Small local support records, without raw browser traffic or account credentials."""
from collections import deque
import hashlib
import os
from pathlib import Path
import time


class Diagnostics:
    def __init__(self, root: Path, clock=time.time):
        self.clock = clock
        self.started_at = clock()
        self.actions = deque(maxlen=40)
        self.pid = os.getpid()
        digest = hashlib.sha256()
        for package in ('core', 'bot', 'browser', 'app'):
            for path in sorted((root / package).glob('*.py')):
                digest.update(path.relative_to(root).as_posix().encode())
                digest.update(path.read_bytes())
        self.code_fingerprint = digest.hexdigest()[:16]

    def action(self, message: dict, status: str) -> dict:
        # Explicit allowlist: never serialize an arbitrary packet or error dump.
        row = {'at': self.clock(), 'action': message.get('t'), 'status': status}
        row.update({key: message[key] for key in ('kind', 'id', 'qty', 'ballId', 'slot') if key in message})
        self.actions.append(row)
        return row

    def snapshot(self, tasks, now: float) -> dict:
        state = []
        for task in tasks:
            row = {'key': task.key, 'failures': task.failures,
                   'retry_in_seconds': round(max(0, task.retry_at - now), 1)}
            pending = getattr(task, '_pending', None)
            if task.key == 'stock' and pending is not None:
                row['pending_purchase'] = {'item': pending.entry.key, 'quantity': pending.qty,
                    'cost': pending.cost, 'confirm_in_seconds': round(max(0, pending.deadline - now), 1)}
            state.append(row)
        return {'version': 1, 'pid': self.pid, 'started_at': self.started_at,
                'code_fingerprint': self.code_fingerprint, 'refresh_seconds': 5,
                'stale_after_seconds': 30, 'recent_actions': list(self.actions), 'task_state': state}
