"""Windows directory notifications -> durable per-message work queue.

Notifications indicate database writes, not a WeChat network callback. A short
debounce allows committed WAL frames to settle; periodic reconciliation recovers
missed notifications. Model calls never run on the observer/sync thread.
"""
import json
import re
import threading
import time
from pathlib import Path
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
import core

CHANGED = threading.Event()
STATUS = {'running': False, 'mode': 'windows_directory_events', 'error': None,
          'last_event': None, 'last_sync': None}


def relevant(path):
    return bool(re.fullmatch(r'message_\d+\.db(?:-wal)?', Path(path).name))


class Handler(FileSystemEventHandler):
    def on_any_event(self, event):
        if not event.is_directory and event.event_type in ('modified', 'created', 'moved', 'deleted'):
            if relevant(event.src_path) or relevant(getattr(event, 'dest_path', '')):
                STATUS['last_event'] = core.now().isoformat()
                CHANGED.set()


def enqueue(mid):
    # Keep even messages ingested by manual synchronization eligible for dispatch.
    with core.db() as c:
        c.execute('INSERT OR IGNORE INTO incoming_jobs(message_id,created) VALUES (?,?)',
                  (mid, core.now().isoformat()))


def reconcile():
    import connectors
    cfg = core.config()
    if cfg['paused'] or not cfg['sync_enabled']:
        return
    with core.db() as c:
        core.disable_unused_placeholder_group(c)
        groups = [r['id'] for r in c.execute('SELECT id FROM groups WHERE enabled=1')]
    errors=[]
    for gid in groups:
        from supervisor import SUPERVISOR
        SUPERVISOR.progress()
        try:
            connectors.sync_group(gid, quiet=True)
        except Exception as exc:
            errors.append(str(exc))
    STATUS['last_sync'] = core.now().isoformat()
    if errors:
        raise ValueError('; '.join(errors))


def worker():
    import connectors
    if core.config()['paused']:
        return
    now_ts = int(core.now().timestamp())
    with core.db() as c:
        # Avoid grabbing a writer lock on every idle poll.
        row = c.execute(
            "SELECT message_id FROM incoming_jobs WHERE state='queued' AND ready_at<=? ORDER BY ready_at, created LIMIT 1",
            (now_ts,),
        ).fetchone()
        if not row or not c.execute(
            "UPDATE incoming_jobs SET state='processing' WHERE message_id=? AND state='queued' AND ready_at<=?",
            (row[0], now_ts),
        ).rowcount:
            return
    try:
        outcome = connectors.process_incoming(row[0], now_ts=now_ts)
        if outcome not in ('aggregating', 'retry'):
            with core.db() as c:
                c.execute("UPDATE incoming_jobs SET state='done' WHERE message_id=? AND state='processing'", (row[0],))
        return False if outcome == 'failed' else 'more'
    except BaseException:
        with core.db() as c:
            c.execute("DELETE FROM inbox WHERE message_id=? AND state='processing'", (row[0],))
            c.execute("UPDATE incoming_jobs SET state='queued', ready_at=? WHERE message_id=? AND state='processing'",
                      (now_ts + 30, row[0]))
        raise


class Listener:
    def __init__(self):
        self.observer = None
        self.folder = None

    def close(self):
        observer, self.observer = self.observer, None
        STATUS['running'] = False
        if observer:
            observer.stop()
            if observer.ident is not None:
                observer.join(2)

    def __call__(self):
        try:
            cfg = core.config()
            if cfg['paused'] or not cfg['sync_enabled']:
                self.close()
                CHANGED.wait(3)
                CHANGED.clear()
                return
            source = core.DATA / 'local-source.json'
            degraded = False
            try:
                if source.exists():
                    folder = Path(json.loads(source.read_text('utf8'))['db_storage']) / 'message'
                    obs = self.observer
                    if not obs or folder != self.folder or not obs.is_alive() or not all(
                            emitter.is_alive() for emitter in obs.emitters):
                        self.close()
                        self.folder = folder
                        self.observer = Observer()
                        self.observer.schedule(Handler(), str(folder), recursive=False)
                        self.observer.start()
                        STATUS['running'] = True
                        CHANGED.set()
                else:
                    self.close()
            except Exception as exc:
                self.close()
                STATUS['error'] = type(exc).__name__
                degraded = True  # Poll even if directory notifications failed.
            if CHANGED.wait(30):
                CHANGED.clear()
                time.sleep(.4)
            try:
                reconcile()
            except Exception as exc:
                STATUS['error'] = str(exc)
                time.sleep(2)
                return False
            if degraded:
                return False
            STATUS['error'] = None
        except Exception as exc:
            STATUS['error'] = str(exc)
            self.close()
            raise


def start():
    with core.db() as c:
        # A crashed model call may be recomputed; outbox ref prevents duplicate sends.
        c.execute("DELETE FROM inbox WHERE state='processing' AND message_id IN (SELECT message_id FROM incoming_jobs WHERE state='processing')")
        c.execute("UPDATE incoming_jobs SET state='queued' WHERE state='processing'")
        c.execute("UPDATE incoming_jobs SET state='queued' WHERE message_id IN (SELECT message_id FROM inbox WHERE state='aggregating')")
    from supervisor import SUPERVISOR
    for i in range(2):
        SUPERVISOR.add(f'answer-{i}', worker, .25, 900)
    SUPERVISOR.add('message-events', Listener(), 0, 600)
