import json
import os
import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import app
import connectors
import core
import group_memory
import knowledge_base
import message_events
import supervisor


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'DATA', tmp_path)
    core.init_db()
    (tmp_path / 'kb').mkdir()
    core.save_config(dict(paused=False, sync_enabled=True, bot_id='self', kb_dir=str(tmp_path / 'kb')))
    with core.db() as c:
        c.execute("INSERT INTO groups(id,name) VALUES ('other','测试群')")
        c.execute("UPDATE groups SET reply_enabled=1,live_after=1")


def test_supervisor_restart_backoff_and_stall():
    now = [100]
    guard = supervisor.Supervisor(lambda: now[0])
    started, release = threading.Event(), threading.Event()
    calls = []

    def tick():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError('sensitive detail')
        started.set()
        release.wait(5)

    try:
        guard.add('sender', tick, 1, 10)
        guard.jobs['sender'].thread.join(2)
        guard.check()
        state = guard.snapshot()
        assert state['threads']['sender']['consecutive_errors'] == 1
        assert 'sensitive detail' not in str(state) and len(calls) == 1
        now[0] += 2
        guard.check()
        assert started.wait(2)
        assert guard.snapshot()['threads']['sender']['restarts'] == 1
        now[0] += 11
        guard.check()
        assert not guard.snapshot()['healthy'] and len(calls) == 2
    finally:
        guard.stop.set()
        release.set()
        guard.jobs['sender'].thread.join(2)
        guard.monitor.join(2)


def test_health_is_minimal_loopback_only(monkeypatch):
    monkeypatch.setattr(supervisor, 'wechat_running', lambda: True)
    client = app.app.test_client()
    base = 'http://127.0.0.1:8765'
    data = client.get('/api/health', base_url=base).get_json()
    assert data['pid'] == os.getpid() and data['wechat_running'] and not data['healthy']
    assert 'threads' in data and 'config' not in data
    assert client.get('/api/health', base_url='http://evil.example').status_code == 403
    assert client.get('/api/health', base_url=base, headers={'Origin': 'https://evil.example'}).status_code == 403
    assert client.get('/api/state', base_url=base).status_code == 403


def test_listener_falls_back_to_polling(monkeypatch):
    (core.DATA / 'local-source.json').write_text('{}')
    calls = []
    monkeypatch.setattr(message_events, 'reconcile', lambda: calls.append(1))
    monkeypatch.setattr(message_events.CHANGED, 'wait', lambda seconds: False)
    assert message_events.Listener()() is False
    assert calls == [1]


def test_wal_concurrent_writers_and_reader():
    with core.db() as c:
        assert c.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert c.execute('PRAGMA busy_timeout').fetchone()[0] >= 5000
        c.execute('BEGIN')
        before = c.execute('SELECT count(*) FROM events').fetchone()[0]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(core.event, map(str, range(48))))
        assert c.execute('SELECT count(*) FROM events').fetchone()[0] == before
    with core.db() as c:
        assert c.execute('SELECT count(*) FROM events').fetchone()[0] == before + 48


def test_worker_recovers_interrupted_claim(monkeypatch):
    mid = core.ingest('demo', [dict(text='test', timestamp=1)], enqueue=True)[0]
    def fail(*args, **kwargs):
        with core.db() as c:
            c.execute("INSERT INTO inbox VALUES (?,'processing',NULL)", (mid,))
        raise RuntimeError()
    monkeypatch.setattr(connectors, 'process_incoming', fail)
    with pytest.raises(RuntimeError):
        message_events.worker()
    with core.db() as c:
        assert c.execute('SELECT state FROM incoming_jobs').fetchone()[0] == 'queued'
        assert not c.execute('SELECT 1 FROM inbox').fetchone()


def test_restart_records_ambiguous_send_once():
    with core.db() as c:
        c.execute("INSERT INTO outbox(group_id,content,status) VALUES ('demo','test','sending')")
    connectors.recover_delivery()
    connectors.recover_delivery()
    with core.db() as c:
        assert c.execute('SELECT status FROM outbox').fetchone()[0] == 'uncertain'
        assert c.execute("SELECT count(*) FROM send_records WHERE status='uncertain'").fetchone()[0] == 1


def test_memory_readonly_identity_and_answer(monkeypatch):
    ts = int(core.now().timestamp())
    msg = dict(timestamp=ts, text='Codex 给个示例 private-marker', sender='same', sender_id='stable-id')
    rows = [dict(msg, id=str(i)) for i in range(2)]
    core.ingest('demo', rows, trusted_source=True)
    core.ingest('demo', rows, trusted_source=True)
    core.ingest('demo', [dict(msg, id='import')])
    core.ingest('demo', [dict(msg, id='self', is_self=True), dict(msg, id='unknown', sender_id=None)],
                trusted_source=True)
    with core.db() as c:
        c.execute('PRAGMA query_only=ON')
        group_memory.refresh(c, core.DATA, ts)
        data = group_memory.context(c, core.DATA, 'demo', 'stable-id')
        assert data['member'] == dict(activity=2, topics=['AI 编程'], preferences=['示例'])
        assert 'member' not in group_memory.context(c, core.DATA, 'demo', 'same')
        assert 'member' not in group_memory.context(c, core.DATA, 'other', 'stable-id')
        assert c.execute('SELECT count(*) FROM member_profiles').fetchone()[0] == 1
        assert not c.execute('SELECT 1 FROM outbox').fetchone()
        with pytest.raises(sqlite3.OperationalError):
            c.execute('DELETE FROM member_profiles')
    exported = ''.join(p.read_text('utf8') for p in (core.DATA / 'memory').rglob('*.md'))
    assert all(x not in exported for x in ('private-marker', 'stable-id', 'same'))
    assert 'AI 编程' in data['index']
    (core.DATA / 'kb' / 'faq.md').write_text('# Codex\n运行本地测试。', encoding='utf8')
    prompts = []
    def fake_llm(system, prompt, **kwargs):
        if '思考大脑' in system:
            return '{"mode":"chat","use_kb":false,"use_web":false}'
        prompts.append(json.loads(prompt))
        return '测试回答'
    monkeypatch.setattr(core, 'llm', fake_llm)
    mid = core.ingest('demo', [dict(msg, id='ask', mentions=['self'], text='Codex 怎么用')])[0]
    assert connectors.process_incoming(mid) == 'draft'
    assert prompts[0]['memory'] == data and '运行本地测试' in prompts[0]['knowledge']
    with core.db() as c:
        assert c.execute('SELECT activity FROM member_profiles').fetchone()[0] == 2


def test_kb_corruption_encoding_long_section_and_group_collision():
    kb = core.DATA / 'kb'
    assert knowledge_base.search('提示词') == ([], '')
    (kb / 'bad.md').write_bytes(b'\xff\xfe\x00')
    (kb / 'faq.md').write_bytes(('# 使用\n' + '甲' * 2200 + 'prompt 示例').encode('gb18030'))
    (kb / 'brief.md').write_text('# 知识库\n配置检索。', encoding='utf-16')
    assert 'prompt 示例' in knowledge_base.search('提示词怎么写')[1]
    assert '配置检索' in knowledge_base.search('知识库')[1]
    assert len(knowledge_base.search('知识库', max_chars=9)[1]) <= 9
    knowledge_base.save_daily_summary('2026-01-01', '群一', '测试', '隔离测试内容')
    assert not knowledge_base.search('隔离测试', '群二')[0]


@pytest.mark.skipif(os.name != 'nt', reason='Windows guard')
def test_keepalive_with_fake_processes(tmp_path):
    result = subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                             '-File', str(Path(__file__).with_name('guard_simulation.ps1')), str(tmp_path)],
                            capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stderr
    assert b'GUARD_OK' in result.stdout


def test_all_background_roles_healthy_while_paused(monkeypatch):
    import task_scheduler
    core.save_config({'paused': True})
    guard = supervisor.Supervisor()
    monkeypatch.setattr(supervisor, 'SUPERVISOR', guard)
    monkeypatch.setattr(task_scheduler, 'SCHEDULER', task_scheduler.StandaloneScheduler())
    monkeypatch.setattr(supervisor, 'wechat_running', lambda: False)
    try:
        connectors.start_scheduler()
        res = app.app.test_client().get('/api/health', base_url='http://localhost:8765').get_json()
        assert res['healthy'] and not res['wechat_running']
        assert set(res['threads']) == {'answer-0', 'answer-1', 'message-events', 'group-memory',
                                      'delivery', 'reports', 'standalone-scheduler'}
    finally:
        guard.stop.set()
        message_events.CHANGED.set()
        guard.monitor.join(2)
        for job in guard.jobs.values():
            job.thread.join(4)
            assert not job.thread.is_alive()
        message_events.CHANGED.clear()


def test_concurrent_monitor_dedup():
    import codex_watch
    evt = dict(event_key='same', title='test', source='test', summary='test', event_type='test')
    def publish(ts):
        return codex_watch._persist_and_dispatch([evt], ts, False, {})
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(map(len, pool.map(publish, range(100, 108)))) == 1


def test_long_import_keeps_job_and_profile_counts():
    rows = [dict(id=str(i), text='AI 编程', sender_id='member', timestamp=i+1) for i in range(520)]
    assert len(core.ingest('demo', rows, enqueue=True, trusted_source=True)) == 520
    assert not core.ingest('demo', rows, enqueue=True, trusted_source=True)
    with core.db() as c:
        assert c.execute('SELECT count(*) FROM incoming_jobs').fetchone()[0] == 520
        assert c.execute('SELECT activity FROM member_profiles').fetchone()[0] == 520
