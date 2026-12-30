"""Supervise independent periodic workers. Never clone a stalled sender."""
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable

import psutil


@dataclass
class Job:
    tick: Callable
    interval: float
    timeout: float
    beat: float
    thread: threading.Thread | None = None
    errors: int = 0
    starts: int = 0
    retry_at: float = 0
    last_error: str = ''


class Supervisor:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.RLock()
        self.jobs = {}
        self.stop = threading.Event()
        self.monitor = None
        self.last_check = clock()

    def add(self, name, tick, interval, timeout):
        with self.lock:
            if name in self.jobs:
                return
            self.jobs[name] = Job(tick, interval, timeout, self.clock())
            if self.monitor is None or not self.monitor.is_alive():
                self.monitor = threading.Thread(target=self._watch, daemon=True, name='watchdog')
                self.monitor.start()
            self.check()

    def _watch(self):
        while not self.stop.wait(1):
            self.check()

    def check(self):
        with self.lock:
            self.last_check = self.clock()
            for name, job in self.jobs.items():
                if job.thread and job.thread.is_alive():
                    continue
                if self.last_check < job.retry_at:
                    continue
                job.thread = threading.Thread(target=self._run, args=(job,), daemon=True, name=name)
                job.beat = self.last_check
                try:
                    job.thread.start()
                    job.starts += 1
                except RuntimeError as exc:
                    self._failed(job, exc)

    def _failed(self, job, exc):
        job.errors += 1
        job.last_error = type(exc).__name__
        job.retry_at = self.clock() + min(60, 2 ** min(job.errors, 6))

    def _run(self, job):
        try:
            while not self.stop.is_set():
                result = job.tick()
                with self.lock:
                    job.beat = self.clock()
                    job.errors = job.errors + 1 if result is False else 0
                    job.last_error = 'degraded' if result is False else ''
                delay = 0 if result == 'more' else job.interval
                if result is False:
                    delay = max(delay, min(60, 2 ** min(job.errors, 6)))
                if self.stop.wait(delay):
                    break
        except BaseException as exc:
            # Reporting must work even when the SQLite event log is unavailable.
            with self.lock:
                self._failed(job, exc)

    def progress(self):
        # A long batch can legitimately span many network calls.
        current = threading.current_thread()
        with self.lock:
            job = self.jobs.get(current.name)
            if job and job.thread is current:
                job.beat = self.clock()

    def snapshot(self):
        with self.lock:
            now = self.clock()
            jobs = {}
            for name, job in self.jobs.items():
                alive = bool(job.thread and job.thread.is_alive())
                age = max(0, now - job.beat)
                jobs[name] = dict(alive=alive, heartbeat_age_sec=round(age, 2),
                                  healthy=alive and age <= job.timeout,
                                  recovering=not alive and job.errors < 5 and now < job.retry_at + 3,
                                  consecutive_errors=job.errors, last_error=job.last_error,
                                  restarts=max(0, job.starts - 1))
            monitor_ok = bool(self.monitor and self.monitor.is_alive() and now-self.last_check < 10)
            return dict(pid=os.getpid(), process_alive=True, watchdog_alive=monitor_ok,
                        healthy=monitor_ok and all(j['healthy'] or j['recovering'] for j in jobs.values()),
                        degraded=not monitor_ok or any(not j['healthy'] or j['consecutive_errors'] for j in jobs.values()), threads=jobs)


def wechat_running():
    try:
        return any((p.info['name'] or '').lower() in ('weixin.exe', 'wechat.exe')
                   for p in psutil.process_iter(['name']))
    except (psutil.Error, OSError):
        return None


SUPERVISOR = Supervisor()
