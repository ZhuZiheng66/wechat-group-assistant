"""Lightweight standalone background scheduler with interval/cron, jitter, and circuit breaker.

Runs isolated periodic jobs outside the chat/Q&A context. After 5 consecutive failures
(configurable per job), the job automatically opens its circuit breaker and pauses until
explicitly reset.
"""
from datetime import datetime, timedelta
import random
import threading
import core


def _parse_cron_field(expr: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in str(expr).split(','):
        part = part.strip()
        if not part:
            raise ValueError('Cron 字段不能为空')
        step = 1
        if '/' in part:
            base, step_str = part.split('/', 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f'无效 Cron 步长：{part}')
            step = int(step_str)
        else:
            base = part
        if base == '*':
            start, end = lo, hi
        elif '-' in base:
            a_str, b_str = base.split('-', 1)
            if not (a_str.isdigit() and b_str.isdigit()):
                raise ValueError(f'无效 Cron 范围：{part}')
            start, end = int(a_str), int(b_str)
            if start > end or start < lo or end > hi:
                raise ValueError(f'Cron 范围越界：{part}')
        elif base.isdigit():
            start = end = int(base)
            if start < lo or end > hi:
                raise ValueError(f'Cron 数值越界：{part}')
        else:
            raise ValueError(f'无效 Cron 字段：{part}')
        out.update(range(start, end + 1, step))
    if not out:
        raise ValueError('Cron 字段无有效取值')
    return out


def parse_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    """Parse standard 5-field cron expression: minute hour dom month dow (0 or 7 = Sunday)."""
    parts = str(expr or '').strip().split()
    if len(parts) != 5:
        raise ValueError('Cron 表达式必须包含 5 个字段（分 时 日 月 周）')
    mins = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    doms = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    dows_raw = _parse_cron_field(parts[4], 0, 7)
    dows = {0 if d == 7 else d for d in dows_raw}
    return mins, hours, doms, months, dows


def next_cron_ts(expr: str, after_ts: int) -> int:
    """Compute the next Unix timestamp matching a 5-field cron expression in core.TZ."""
    mins, hours, doms, months, dows = parse_cron(expr)
    dt = datetime.fromtimestamp(int(after_ts), core.TZ).replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = dt + timedelta(days=366)
    while dt <= limit:
        # Python weekday(): Monday=0..Sunday=6; standard cron dow: Sunday=0, Monday=1..Saturday=6
        cron_dow = (dt.weekday() + 1) % 7
        if (
            dt.month in months
            and dt.day in doms
            and cron_dow in dows
            and dt.hour in hours
            and dt.minute in mins
        ):
            return int(dt.timestamp())
        dt += timedelta(minutes=1)
    raise ValueError(f'一年内未找到匹配的 Cron 触发时间：{expr}')


class StandaloneScheduler:
    """Minimal thread-safe scheduler backed by SQLite scheduled_jobs."""

    def __init__(self, max_failures_default: int = 5):
        self._lock = threading.RLock()
        self._jobs: dict[str, dict] = {}
        self._started = False
        self._max_failures_default = max(1, int(max_failures_default))

    def register(
        self,
        name: str,
        fn,
        *,
        interval_sec: int = 300,
        cron_expr: str = '',
        jitter_sec: int = 0,
        max_failures: int | None = None,
        enabled_fn=None,
        schedule_fn=None,
    ):
        """Register an isolated job. Optional schedule_fn() dynamically returns (interval_sec, cron_expr, jitter_sec)."""
        with self._lock:
            self._jobs[name] = {
                'name': name,
                'fn': fn,
                'interval_sec': max(10, int(interval_sec)),
                'cron_expr': str(cron_expr or '').strip(),
                'jitter_sec': max(0, int(jitter_sec)),
                'max_failures': max(1, int(max_failures or self._max_failures_default)),
                'enabled_fn': enabled_fn or (lambda: True),
                'schedule_fn': schedule_fn,
            }
            self._ensure_row(name)

    def _job_schedule(self, job: dict) -> tuple[int, str, int]:
        if job.get('schedule_fn'):
            iv, cron, jit = job['schedule_fn']()
            return max(10, int(iv)), str(cron or '').strip(), max(0, int(jit))
        return job['interval_sec'], job['cron_expr'], job['jitter_sec']

    def _ensure_row(self, name: str):
        job = self._jobs[name]
        iv, cron, _ = self._job_schedule(job)
        kind = 'cron' if cron else 'interval'
        spec = cron if cron else str(iv)
        with core.db() as c:
            c.execute(
                '''INSERT OR IGNORE INTO scheduled_jobs(
                     name, schedule_kind, schedule_spec, max_failures,
                     consecutive_failures, circuit_open, next_run_ts
                   ) VALUES (?,?,?,?,0,0,0)''',
                (name, kind, spec, job['max_failures']),
            )

    def _compute_next_ts(self, iv: int, cron: str, jitter_sec: int, base_ts: int) -> int:
        jitter = random.uniform(0, jitter_sec) if jitter_sec > 0 else 0.0
        if cron:
            try:
                return int(next_cron_ts(cron, base_ts) + jitter)
            except ValueError:
                pass
        return int(base_ts + iv + jitter)

    def reset_circuit(self, name: str, run_soon: bool = True) -> dict:
        with self._lock:
            if name not in self._jobs:
                raise ValueError(f'定时任务不存在：{name}')
            self._ensure_row(name)
            next_ts = 0 if run_soon else int(core.now().timestamp())
            with core.db() as c:
                c.execute(
                    '''UPDATE scheduled_jobs
                       SET consecutive_failures=0, circuit_open=0, last_error='', next_run_ts=?
                       WHERE name=?''',
                    (next_ts, name),
                )
            core.event(f'定时任务 {name} 已解除熔断并恢复调度')
            return self.status(name)

    def status(self, name: str | None = None):
        with self._lock:
            for jname in self._jobs:
                self._ensure_row(jname)
            with core.db() as c:
                if name:
                    row = c.execute('SELECT * FROM scheduled_jobs WHERE name=?', (name,)).fetchone()
                    if not row:
                        return None
                    d = dict(row)
                    job = self._jobs.get(name)
                    if job:
                        d['enabled'] = bool(job['enabled_fn']())
                        iv, cron, jit = self._job_schedule(job)
                        d['interval_sec'] = iv
                        d['cron_expr'] = cron
                        d['jitter_sec'] = jit
                    return d
                rows = [dict(r) for r in c.execute('SELECT * FROM scheduled_jobs ORDER BY name').fetchall()]
            for d in rows:
                job = self._jobs.get(d['name'])
                if job:
                    d['enabled'] = bool(job['enabled_fn']())
                    iv, cron, jit = self._job_schedule(job)
                    d['interval_sec'] = iv
                    d['cron_expr'] = cron
                    d['jitter_sec'] = jit
            return rows

    def run_job(self, name: str, now_ts: int | None = None, ignore_circuit: bool = False) -> dict:
        with self._lock:
            if name not in self._jobs:
                raise ValueError(f'定时任务不存在：{name}')
            job = self._jobs[name]
            self._ensure_row(name)
            ts = int(now_ts if now_ts is not None else core.now().timestamp())
            now_iso = datetime.fromtimestamp(ts, core.TZ).isoformat()
            iv, cron, jit = self._job_schedule(job)
            kind = 'cron' if cron else 'interval'
            spec = cron if cron else str(iv)
            with core.db() as c:
                row = dict(c.execute('SELECT * FROM scheduled_jobs WHERE name=?', (name,)).fetchone())
            if row['circuit_open'] and not ignore_circuit:
                return {'name': name, 'skipped': True, 'reason': 'circuit_open'}

        try:
            result = job['fn']()
        except Exception as exc:
            err = f'{type(exc).__name__}: {exc}'[:300]
            with self._lock:
                with core.db() as c:
                    row = dict(c.execute('SELECT * FROM scheduled_jobs WHERE name=?', (name,)).fetchone())
                    fails = int(row['consecutive_failures']) + 1
                    max_f = int(job['max_failures'])
                    tripped = 1 if fails >= max_f else 0
                    next_ts = self._compute_next_ts(iv, cron, jit, ts)
                    c.execute(
                        '''UPDATE scheduled_jobs
                           SET schedule_kind=?, schedule_spec=?, consecutive_failures=?,
                               circuit_open=?, last_run_at=?, last_error=?, next_run_ts=?
                           WHERE name=?''',
                        (kind, spec, fails, tripped, now_iso, err, next_ts, name),
                    )
                if tripped:
                    core.event(
                        f'独立定时任务 {name} 连续失败 {fails} 次，已自动熔断暂停（{err}）',
                        'error',
                    )
                return {
                    'name': name,
                    'ok': False,
                    'error': err,
                    'consecutive_failures': fails,
                    'circuit_open': bool(tripped),
                }

        with self._lock:
            next_ts = self._compute_next_ts(iv, cron, jit, ts)
            with core.db() as c:
                c.execute(
                    '''UPDATE scheduled_jobs
                       SET schedule_kind=?, schedule_spec=?, consecutive_failures=0,
                           circuit_open=0, last_run_at=?, last_ok_at=?, last_error='', next_run_ts=?
                       WHERE name=?''',
                    (kind, spec, now_iso, now_iso, next_ts, name),
                )
        return {'name': name, 'ok': True, 'result': result, 'next_run_ts': next_ts}

    def tick(self, now_ts: int | None = None) -> list[dict]:
        """Run all enabled, non-tripped due jobs once. Safe to call in tests synchronously."""
        ts = int(now_ts if now_ts is not None else core.now().timestamp())
        with self._lock:
            names = list(self._jobs.keys())
        outcomes = []
        for name in names:
            with self._lock:
                job = self._jobs[name]
                self._ensure_row(name)
                if not job['enabled_fn']():
                    continue
                with core.db() as c:
                    row = dict(c.execute('SELECT * FROM scheduled_jobs WHERE name=?', (name,)).fetchone())
                if row['circuit_open']:
                    continue
                if int(row['next_run_ts'] or 0) > ts:
                    continue
            outcomes.append(self.run_job(name, now_ts=ts))
        return outcomes

    def start(self, poll_sec: int = 10):
        with self._lock:
            if self._started:
                return
            self._started = True

        from supervisor import SUPERVISOR
        SUPERVISOR.add('standalone-scheduler', self.tick, max(2, int(poll_sec)), 600)


SCHEDULER = StandaloneScheduler(max_failures_default=5)
