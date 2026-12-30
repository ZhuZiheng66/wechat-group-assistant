from datetime import datetime
from types import SimpleNamespace
import pytest
import core
import connectors
import send_guard
import task_scheduler
import codex_watch
import transport
import quoted_images
import app as web_app


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'DATA', tmp_path / 'private')
    core.DATA.mkdir(parents=True, exist_ok=True)
    core.init_db()
    with core.db() as c:
        c.execute("UPDATE groups SET remote_id='demo@chatroom', enabled=1, reply_enabled=1, live_after=1 WHERE id='demo'")
        c.execute("INSERT INTO groups(id,name,remote_id,enabled,reply_enabled,live_after) VALUES ('g2','第二测试群','g2@chatroom',1,1,1)")
    core.save_config({'paused': False, 'bot_id': 'bot_self', 'transport': 'foreground_ocr'})
    yield tmp_path


# ---------------------------------------------------------------------------
# 1. Send Guard: sliding-window rate limits, similarity dedup, ledger, auth
# ---------------------------------------------------------------------------

def test_send_guard_group_and_global_hourly_limits():
    core.save_config({'send_global_hourly_limit': 3, 'send_group_hourly_limit': 2, 'send_dedup_window_sec': 0})
    t0 = 1_760_000_000

    # Group 'demo' sends 2 unique messages -> hits per-group hourly limit (2)
    for i in range(2):
        ok, code, _ = send_guard.check_send_allowed('demo', f'测试消息 {i}', now_ts=t0 + i)
        assert ok and code == 'allowed'
        send_guard.record_send('demo', f'测试消息 {i}', status='sent', kind='answer', now_ts=t0 + i)

    ok, code, reason = send_guard.check_send_allowed('demo', '第三条本群消息', now_ts=t0 + 10)
    assert not ok and code == 'blocked_rate' and '单群每小时限流' in reason

    # Group 'g2' still has 1 slot left before hitting global hourly limit (3)
    ok, code, _ = send_guard.check_send_allowed('g2', '二群第一条', now_ts=t0 + 20)
    assert ok and code == 'allowed'
    send_guard.record_send('g2', '二群第一条', status='sent', kind='answer', now_ts=t0 + 20)

    ok, code, reason = send_guard.check_send_allowed('g2', '二群第二条触发全局限流', now_ts=t0 + 30)
    assert not ok and code == 'blocked_rate' and '全局每小时限流' in reason

    # After 3601 seconds, sliding window expires and sending is allowed again
    ok, code, _ = send_guard.check_send_allowed('demo', '一小时后的消息', now_ts=t0 + 3605)
    assert ok and code == 'allowed'

    snap = send_guard.summary(limit=10, now_ts=t0 + 30)
    assert snap['global_hourly_used'] == 3
    assert snap['blocked_last_hour'] == 2


def test_send_guard_dedup_exact_and_near_duplicate_and_transport_integration(monkeypatch):
    core.save_config({'send_global_hourly_limit': 30, 'send_group_hourly_limit': 12, 'send_dedup_window_sec': 300, 'send_dedup_similarity': 0.85})
    now_iso = core.now().isoformat()
    with core.db() as c:
        c.execute("INSERT INTO outbox(group_id,content,kind,ref,created) VALUES ('demo','今天晚上的版本发布改到九点半进行，请大家知悉','answer','r1',?)", (now_iso,))
        c.execute("INSERT INTO outbox(group_id,content,kind,ref,created) VALUES ('demo','今天晚上的版本发布改到九点半进行，请大家知悉！','answer','r2',?)", (now_iso,))
        c.execute("INSERT INTO outbox(group_id,content,kind,ref,created) VALUES ('demo','完全不同的第二条技术回答内容','answer','r3',?)", (now_iso,))

    sent = []
    monkeypatch.setattr(transport, 'send_once', lambda g, txt: sent.append(txt) or True)
    monkeypatch.setattr(transport.time, 'sleep', lambda *a: None)
    import local_source
    ts = int(core.now().timestamp())
    monkeypatch.setattr(local_source, 'read_group', lambda g: {
        'rows': [dict(id=f's{i}', text=t, sender='self', is_self=True, timestamp=ts) for i, t in enumerate(sent)]
    })

    transport.deliver_pending()
    transport.deliver_pending()
    assert len(sent) == 2
    assert sent[0].startswith('今天晚上的版本发布')
    assert sent[1] == '完全不同的第二条技术回答内容'

    with core.db() as c:
        out_status = {r['ref']: r['status'] for r in c.execute('SELECT ref,status FROM outbox').fetchall()}
        assert out_status == {'r1': 'sent', 'r2': 'cancelled', 'r3': 'sent'}
        ledger_statuses = [r['status'] for r in c.execute('SELECT status FROM send_records ORDER BY id').fetchall()]
        assert ledger_statuses == ['sent', 'blocked_dup', 'sent']


def test_admin_sender_id_only_never_nickname():
    core.save_config({'admin_sender_ids': ['demo_member_owner_001', 'demo_member_admin_002']})
    assert send_guard.is_admin_sender('demo_member_owner_001') is True
    assert send_guard.is_admin_sender('demo_member_admin_002') is True
    # Impersonated nickname or empty value must never pass
    assert send_guard.is_admin_sender('群主') is False
    assert send_guard.is_admin_sender('demo_member_owner_001 群主') is False
    assert send_guard.is_admin_sender('') is False
    assert send_guard.is_admin_sender(None) is False


# ---------------------------------------------------------------------------
# 2. @ Aggregation Window: merge rapid follow-up texts/images from same sender
# ---------------------------------------------------------------------------

def test_aggregation_window_merges_rapid_messages_and_images(monkeypatch):
    with core.db() as c:
        c.execute("UPDATE groups SET aggregate_window_sec=15 WHERE id='demo'")

    t0 = int(core.now().timestamp()) - 30
    ids = core.ingest('demo', [
        dict(id='a1', sender='成员甲', sender_id='demo_member_a', ts=t0, timestamp=t0, text='@助手\u2005帮我看下这个报错', mentions=['bot_self']),
        dict(id='a2', sender='成员甲', sender_id='demo_member_a', ts=t0 + 4, timestamp=t0 + 4, text='报错日志是 KeyError: token', mentions=[]),
        dict(id='a3', sender='成员甲', sender_id='demo_member_a', ts=t0 + 8, timestamp=t0 + 8, text='@助手\u2005顺便看我刚发的截图', mentions=['bot_self']),
        # Different sender in same timeframe must stay isolated
        dict(id='b1', sender='成员乙', sender_id='demo_member_b', ts=t0 + 5, timestamp=t0 + 5, text='我是乙的无关发言', mentions=[]),
    ])
    mid1, _, mid3, _ = ids

    captured = []
    monkeypatch.setattr(core, 'answer', lambda gid, q, **kw: captured.append((gid, q, kw)) or {'answer': '已合并分析报错和截图'})
    fake_pic = {'url': 'data:image/jpeg;base64,fake', 'description': 'error screenshot'}
    monkeypatch.setattr(quoted_images, 'load_recent_by_sender', lambda gid, sid, ts, window_sec=90: fake_pic if sid == 'demo_member_a' else None)

    # Before window expires (t0 + 10 < deadline t0 + 8 + 15 = t0 + 23): anchor waits, sibling merges
    assert connectors.process_incoming(mid1, now_ts=t0 + 10) == 'aggregating'
    assert connectors.process_incoming(mid3, now_ts=t0 + 11) == 'merged'
    assert captured == []

    # After window expires (t0 + 24 >= t0 + 23): anchor fires once with all 3 messages + recent image
    assert connectors.process_incoming(mid1, now_ts=t0 + 24) == 'draft'
    assert len(captured) == 1
    gid, merged_q, kw = captured[0]
    assert gid == 'demo'
    assert '帮我看下这个报错' in merged_q
    assert 'KeyError: token' in merged_q
    assert '顺便看我刚发的截图' in merged_q
    assert '我是乙的无关发言' not in merged_q
    assert kw.get('image') == fake_pic

    # Re-processing merged sibling must not trigger duplicate answer
    assert connectors.process_incoming(mid3, now_ts=t0 + 25) == 'merged'
    with core.db() as c:
        assert c.execute('SELECT count(*) FROM outbox').fetchone()[0] == 1
        st = {r['message_id']: r['state'] for r in c.execute('SELECT message_id,state FROM inbox').fetchall()}
        assert st[mid1] == 'draft' and st[mid3] == 'merged'


# ---------------------------------------------------------------------------
# 3. Standalone Scheduler: interval/cron, jitter, 5-failure circuit breaker
# ---------------------------------------------------------------------------

def test_standalone_scheduler_cron_jitter_and_circuit_breaker(monkeypatch):
    # Verify 5-field cron parsing & next trigger computation
    base = core.timestamp('2026-12-28T10:03:00+08:00')
    nxt = task_scheduler.next_cron_ts('*/15 * * * *', base)
    assert datetime.fromtimestamp(nxt, core.TZ).strftime('%H:%M') == '10:15'
    with pytest.raises(ValueError):
        task_scheduler.parse_cron('bad cron')

    sched = task_scheduler.StandaloneScheduler(max_failures_default=5)
    monkeypatch.setattr(task_scheduler.random, 'uniform', lambda a, b: 7.0 if b > 0 else 0.0)

    attempts = {'n': 0}
    def flaky():
        attempts['n'] += 1
        raise RuntimeError('upstream timeout')

    sched.register('demo_job', flaky, interval_sec=60, jitter_sec=15, max_failures=5)

    t = 1_760_000_000
    for i in range(5):
        res = sched.tick(now_ts=t + i * 100)
        assert len(res) == 1 and res[0]['ok'] is False
        assert res[0]['consecutive_failures'] == i + 1
        assert res[0]['circuit_open'] is (i == 4)

    # 6th tick must be skipped because circuit breaker is open
    assert sched.tick(now_ts=t + 1000) == []
    assert attempts['n'] == 5

    # Verify zero contamination of Q&A tables
    with core.db() as c:
        assert c.execute('SELECT count(*) FROM messages').fetchone()[0] == 0
        assert c.execute('SELECT count(*) FROM inbox').fetchone()[0] == 0

    # Reset circuit breaker -> resumes normally and resets failure counter on success
    sched.reset_circuit('demo_job')
    sched._jobs['demo_job']['fn'] = lambda: {'status': 'ok'}
    res = sched.tick(now_ts=t + 2000)
    assert len(res) == 1 and res[0]['ok'] is True
    # next_run_ts reflects interval (60) + mocked jitter (7)
    assert res[0]['next_run_ts'] == t + 2000 + 67
    st = sched.status('demo_job')
    assert st['circuit_open'] == 0 and st['consecutive_failures'] == 0


# ---------------------------------------------------------------------------
# 4. Codex Reset Watch: OpenAI Status, RSS feed, local probe, 24h dedup & safety
# ---------------------------------------------------------------------------

def test_codex_watch_status_json_feed_and_24h_dedup():
    status_payload = {
        'incidents': [
            {
                'id': 'inc_codex_001',
                'name': 'Codex CLI rate limits lifted and quota reset',
                'status': 'resolved',
                'impact': 'minor',
                'shortlink': 'https://status.openai.com/incidents/inc_codex_001',
                'updated_at': '2026-12-28T06:00:00Z',
                'incident_updates': [{'body': 'Codex usage limits have been reset for affected users.'}],
            },
            {
                'id': 'inc_unrelated',
                'name': 'Image generation latency',
                'status': 'resolved',
                'impact': 'minor',
                'incident_updates': [{'body': 'Unrelated service.'}],
            },
        ],
        'components': [
            {'id': 'comp_codex', 'name': 'Codex', 'status': 'major_outage'},
        ],
    }
    rss_xml = '''<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>AI Updates</title>
      <item>
        <guid>feed-codex-reset-99</guid>
        <title>Codex quota reset announcement</title>
        <description>Weekly Codex allowance reset early for all Pro users.</description>
        <link>https://example.org/codex-reset</link>
      </item>
      <item>
        <guid>feed-other</guid>
        <title>Regular weekly newsletter</title>
        <description>Nothing about limits.</description>
      </item>
    </channel></rss>'''

    def fake_get(url, timeout=None):
        if 'summary.json' in url:
            return SimpleNamespace(ok=True, status_code=200, json=lambda: status_payload, text='')
        return SimpleNamespace(ok=True, status_code=200, text=rss_xml)

    core.save_config({
        'codex_watch_enabled': True,
        'codex_watch_auto_send': False,  # Default safe: preview only
        'codex_watch_feed_urls': ['https://example.org/feed.xml'],
    })

    t0 = 1_766_900_000
    r1 = codex_watch.check_once(now_ts=t0, http_get=fake_get)
    assert r1['created'] == 2  # 1 status incident + 1 RSS item
    with core.db() as c:
        assert c.execute('SELECT count(*) FROM outbox').fetchone()[0] == 0  # auto_send is False

    # Poll again 1 hour later -> 24h dedup suppresses duplicate alerts
    r2 = codex_watch.check_once(now_ts=t0 + 3600, http_get=fake_get)
    assert r2['created'] == 0

    # Component recovers from major_outage -> operational triggers recovery event
    status_payload['components'][0]['status'] = 'operational'
    r3 = codex_watch.check_once(now_ts=t0 + 7200, http_get=fake_get)
    assert r3['created'] == 1
    assert r3['events'][0]['event_type'] == 'outage_recovery'

    # After > 24h, same incident key can notify again if still present
    r4 = codex_watch.check_once(now_ts=t0 + 86401, http_get=fake_get)
    assert r4['created'] >= 1


def test_codex_watch_local_probe_unscheduled_vs_natural_reset():
    t0 = core.timestamp('2026-12-28T10:00:00+08:00')
    reset_at = '2026-12-29T00:00:00+08:00'

    # Baseline read: 18% remaining, natural reset tomorrow
    e0 = codex_watch.evaluate_probe_payload({'remaining_pct': 18, 'reset_at': reset_at}, now_ts=t0, jump_pct=35)
    assert e0 == []

    # 10 minutes later (well before reset_at): remaining jumps to 100% -> unscheduled reset!
    e1 = codex_watch.evaluate_probe_payload({'remaining_pct': 100, 'reset_at': reset_at, 'note': 'bonus reset'}, now_ts=t0 + 600, jump_pct=35)
    assert len(e1) == 1
    assert e1[0]['event_type'] == 'unscheduled_quota_reset'
    assert '18.0%' in e1[0]['summary'] and '100.0%' in e1[0]['summary']

    # Natural reset after expected reset_at must NOT trigger false alarm
    t_after = core.timestamp('2026-12-29T00:05:00+08:00')
    codex_watch.evaluate_probe_payload({'remaining_pct': 10, 'reset_at': reset_at}, now_ts=t_after - 600, jump_pct=35)
    e2 = codex_watch.evaluate_probe_payload({'remaining_pct': 100, 'reset_at': '2026-12-30T00:00:00+08:00'}, now_ts=t_after, jump_pct=35)
    assert e2 == []


def test_codex_watch_early_full_reset_credits_and_silent_probe(monkeypatch, tmp_path):
    from scripts import codex_quota_probe

    # 1. Early full reset on partially used weekly quota (e.g. 84% -> 100%, delta=16 < jump_pct=35)
    t0 = core.timestamp('2026-12-29T23:55:00+08:00')
    weekly_reset = '2027-01-05T12:00:00+08:00'
    assert codex_watch.evaluate_probe_payload(
        {'remaining_pct': 84.0, 'reset_at': weekly_reset, 'reset_credits_count': 0},
        now_ts=t0,
        jump_pct=35,
    ) == []

    # Minor drift (84% -> 86%) must NOT trigger
    assert codex_watch.evaluate_probe_payload(
        {'remaining_pct': 86.0, 'reset_at': weekly_reset, 'reset_credits_count': 0},
        now_ts=t0 + 300,
        jump_pct=35,
    ) == []

    # Early snap back to 98% (e.g. reset to 100% then used 2% before poll) days before weekly_reset -> triggers
    e_full = codex_watch.evaluate_probe_payload(
        {'remaining_pct': 98.0, 'reset_at': '2027-01-06T12:00:00+08:00', 'reset_credits_count': 0},
        now_ts=t0 + 600,
        jump_pct=35,
    )
    assert len(e_full) == 1
    assert e_full[0]['event_type'] == 'unscheduled_quota_reset'
    assert '提前清零回满' in e_full[0]['summary']

    # Early window deadline shift even when already near full (98% -> 100%, reset_at pushed +24h) -> triggers
    e_shift = codex_watch.evaluate_probe_payload(
        {'remaining_pct': 100.0, 'reset_at': '2027-01-07T15:00:00+08:00', 'reset_credits_count': 0},
        now_ts=t0 + 800,
        jump_pct=35,
    )
    assert len(e_shift) == 1
    assert '周期已提前刷新' in e_shift[0]['summary']

    # 2. Reset credits granted (0 -> 1) triggers unscheduled reset alert
    e_cred = codex_watch.evaluate_probe_payload(
        {'remaining_pct': 100.0, 'reset_at': '2027-01-07T15:00:00+08:00', 'reset_credits_count': 1, 'note': '官方发放重置券'},
        now_ts=t0 + 900,
        jump_pct=35,
    )
    assert len(e_cred) == 1
    assert '重置券' in e_cred[0]['title']

    # 3. Probe script payload extraction never leaks sensitive IDs
    extracted = codex_quota_probe.extract_quota_payload(
        {
            'limitId': 'codex',
            'planType': 'plus',
            'primary': {'usedPercent': 14, 'windowDurationMins': 300, 'resetsAt': 1893456000},
            'secondary': {'usedPercent': 16, 'windowDurationMins': 10080, 'resetsAt': 1894060800},
        },
        {'availableCount': 0, 'credits': []},
        probe_source='app_server',
    )
    assert extracted['remaining_pct'] == 84.0
    assert extracted['window_label'] == 'weekly'
    assert extracted['reset_credits_count'] == 0
    assert '7天周额度余 84%' in extracted['note']
    assert '5h窗口余 86%' in extracted['note']

    # Fallback session JSONL parsing works offline for fresh files and rejects stale files
    sess = tmp_path / 'rollout-test.jsonl'
    sess.write_text(
        '{"timestamp":"2026-12-29T00:00:00Z","payload":{"rate_limits":{"plan_type":"plus","secondary":{"used_percent":22,"resets_at":1894060800}}}}\n',
        encoding='utf-8',
    )
    fb = codex_quota_probe.probe_via_sessions(tmp_path)
    assert fb['remaining_pct'] == 78.0 and fb['probe_source'] == 'session_fallback'
    import os
    old_t = os.path.getmtime(sess) - 7200
    os.utime(sess, (old_t, old_t))
    with pytest.raises(RuntimeError):
        codex_quota_probe.probe_via_sessions(tmp_path, max_age_sec=1800)

    # 4. run_local_probe passes CREATE_NO_WINDOW on Windows and sets cwd=core.ROOT
    captured_kwargs = {}
    def fake_run(args, **kwargs):
        captured_kwargs.update(kwargs)
        return SimpleNamespace(returncode=0, stdout='{"remaining_pct": 84.0}', stderr='')
    monkeypatch.setattr(codex_watch.subprocess, 'run', fake_run)
    out = codex_watch.run_local_probe('python scripts/codex_quota_probe.py')
    assert out['remaining_pct'] == 84.0
    assert captured_kwargs['shell'] is False
    assert captured_kwargs['cwd'] == str(core.ROOT)
    assert captured_kwargs['creationflags'] == getattr(codex_watch.subprocess, 'CREATE_NO_WINDOW', 0)


def test_codex_watch_auto_send_and_manual_queue_safety(monkeypatch):
    t0 = int(core.now().timestamp())
    core.save_config({
        'codex_watch_enabled': True,
        'codex_watch_auto_send': True,
        'codex_watch_status_url': '',
        'codex_watch_probe_cmd': 'fake-probe',
        'codex_watch_group_ids': ['demo'],
    })
    res = codex_watch.check_once(
        now_ts=t0,
        http_get=lambda *a, **kw: SimpleNamespace(ok=True, is_redirect=False, json=lambda: {}),
        probe_runner=lambda cmd: {'remaining_pct': 100, 'unscheduled_reset': True, 'note': 'official bonus'},
    )
    assert res['created'] == 1
    eid = res['events'][0]['id']
    with core.db() as c:
        outs = c.execute("SELECT * FROM outbox WHERE kind='codex_watch'").fetchall()
        assert len(outs) == 1 and outs[0]['group_id'] == 'demo'
        assert '官方' not in outs[0]['content'] and 'official bonus' not in outs[0]['content']
        assert '%' not in outs[0]['content'] and '核实' in outs[0]['content']

    # If user turns off codex_watch_auto_send before delivery, auto draft is revoked
    core.save_config({'codex_watch_auto_send': False})
    monkeypatch.setattr(transport, 'send_once', lambda *a: pytest.fail('auto draft must be cancelled when disabled'))
    transport.deliver_pending()
    with core.db() as c:
        assert c.execute("SELECT status FROM outbox WHERE kind='codex_watch'").fetchone()[0] == 'cancelled'

    # Manual confirmation via Web API still queues and delivers even when auto_send=False
    client = web_app.app.test_client()
    base = 'http://127.0.0.1:8765'
    headers = {'X-Local-Token': web_app.TOKEN}
    resp = client.post('/api/codex-watch/queue', base_url=base, headers=headers, json={'event_id': eid, 'group_ids': ['demo']})
    assert resp.status_code == 200 and resp.get_json()['queued'] == 1


def test_web_api_exposes_new_configs_and_validations():
    client = web_app.app.test_client()
    base = 'http://127.0.0.1:8765'
    headers = {'X-Local-Token': web_app.TOKEN}

    # Invalid cron / invalid URL / invalid aggregate window rejected with 400
    assert client.post('/api/config', base_url=base, headers=headers, json={'codex_watch_cron': 'not-a-cron'}).status_code == 400
    assert client.post('/api/config', base_url=base, headers=headers, json={'codex_watch_status_url': 'http://evil.example/status.json'}).status_code == 400
    assert client.post('/api/config', base_url=base, headers=headers, json={'send_global_hourly_limit': -5}).status_code == 400
    assert client.post('/api/groups', base_url=base, headers=headers, json={'id': 'demo', 'name': '示例群', 'aggregate_window_sec': 999}).status_code == 400

    # Valid updates succeed
    assert client.post('/api/config', base_url=base, headers=headers, json={
        'send_global_hourly_limit': 25,
        'send_group_hourly_limit': 10,
        'send_dedup_window_sec': 180,
        'admin_sender_ids': 'demo_member_admin_1, demo_member_admin_2',
        'codex_watch_enabled': True,
        'codex_watch_auto_send': False,
        'codex_watch_cron': '*/10 * * * *',
    }).status_code == 200
    assert client.post('/api/groups', base_url=base, headers=headers, json={
        'id': 'demo', 'name': '示例群', 'remote_id': 'demo@chatroom', 'enabled': True, 'reply_enabled': True, 'aggregate_window_sec': 18,
    }).status_code == 200

    st = client.get('/api/state', base_url=base, headers=headers)
    assert st.status_code == 200
    data = st.get_json()
    assert data['send_guard']['global_hourly_limit'] == 25
    assert data['codex_watch']['job']['name'] == 'codex_reset_watch'
    demo_g = next(g for g in data['groups'] if g['id'] == 'demo')
    assert demo_g['aggregate_window_sec'] == 18
    assert data['config']['admin_sender_ids'] == ['demo_member_admin_1', 'demo_member_admin_2']

    # Scheduler reset endpoint works
    r_reset = client.post('/api/scheduler/reset', base_url=base, headers=headers, json={'name': 'codex_reset_watch'})
    assert r_reset.status_code == 200 and r_reset.get_json()['ok'] is True
