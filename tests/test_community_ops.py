import json
from pathlib import Path
import pytest
import core
import connectors
import knowledge_base
import knowledge_distill
import ai_radar
import send_guard
import task_scheduler
import transport
import app as web_app


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'DATA', tmp_path / 'private')
    core.DATA.mkdir(parents=True, exist_ok=True)
    kb = tmp_path / 'kb'
    kb.mkdir(parents=True, exist_ok=True)
    (kb / '01-高频问题FAQ总表.md').write_text('# FAQ\n\n## 测试\n基础问答内容。\n', encoding='utf-8')
    core.init_db()
    with core.db() as c:
        c.execute("UPDATE groups SET remote_id='demo@chatroom', enabled=1, reply_enabled=1, live_after=1 WHERE id='demo'")
        c.execute("INSERT INTO groups(id,name,remote_id,enabled,reply_enabled,live_after) VALUES ('g2','隔离二群','g2@chatroom',1,1,1)")
    core.save_config({'kb_dir': str(kb), 'paused': False, 'bot_id': 'bot_self', 'transport': 'foreground_ocr'})
    yield tmp_path


# ---------------------------------------------------------------------------
# 1. Autonomous Local Group Knowledge Distillation + 4-Line RAG Header Search
# ---------------------------------------------------------------------------

def test_kb_auto_distill_writes_4line_rag_header_dedups_merges_and_isolates_groups():
    t0 = core.timestamp('2026-12-29T10:00:00+08:00')
    # Create legacy dream_notes table to verify seamless integration with existing prod DBs
    with core.db() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS dream_notes(
            id TEXT PRIMARY KEY, group_id TEXT NOT NULL, start_ts INTEGER NOT NULL,
            end_ts INTEGER NOT NULL, topics TEXT DEFAULT '', content TEXT NOT NULL, created TEXT NOT NULL)''')
        c.execute(
            'INSERT INTO dream_notes VALUES (?,?,?,?,?,?,?)',
            ('dn1', 'demo', t0 - 3600, t0, 'Codex代理排障', '群友实测 Codex 卡 Reconnecting 时切全局 TUN 或改直连节点可秒连。', '2026-12-29T10:00:00+08:00'),
        )
    # Ingest water + high-value messages (with secrets to verify sanitization)
    core.ingest('demo', [
        dict(id='w1', sender='群友甲', sender_id='wxid_test123', timestamp=t0 + 10, text='哈哈哈哈'),
        dict(id='m1', sender='群友甲', sender_id='wxid_test123', timestamp=t0 + 20,
             text='Codex CLI 报 403 且卡 Reconnecting，我把代理切到 TUN 模式后立刻好了，别发 sk-abc12345678901234 出来'),
    ], trusted_source=True)

    calls = []
    def fake_llm_first(sys_prompt, user_prompt, max_tokens=2200):
        calls.append(user_prompt)
        return json.dumps({
            'entries': [
                {
                    'module': '报错排查指南',
                    'title': 'Codex CLI 卡 Reconnecting 与 403 排障',
                    'tags': ['Codex', 'Reconnecting', 'TUN代理', '403'],
                    'summary': '开启 TUN 虚拟网卡或更换纯净出口节点可解决 Codex 持续重连问题。',
                    'content': '1. 检查代理是否仅开系统代理而未覆盖终端流量。\n2. 开启 TUN 模式并重启终端。',
                }
            ]
        }, ensure_ascii=False)

    res1 = knowledge_distill.distill_group('demo', force=False, now_ts=t0 + 60, llm_fn=fake_llm_first)
    assert not res1['skipped']
    assert res1['added'] == 1 and res1['merged'] == 0 and len(res1['files']) == 1
    # Verify secrets/wxid were sanitized before reaching LLM
    assert 'sk-abc12345678901234' not in calls[0]
    assert 'wxid_test123' not in calls[0]

    md_path = Path(res1['files'][0])
    assert md_path.exists()
    assert md_path.is_relative_to(core.DATA / 'knowledge_auto')
    raw_md = md_path.read_text(encoding='utf-8')
    # Verify strict 4-line lightweight RAG header: module / tags / updated / summary
    lines = raw_md.splitlines()
    assert lines[0] == '---'
    assert lines[1].startswith('module: ')
    assert lines[2].startswith('tags: ')
    assert lines[3].startswith('updated: 2026-12-29')
    assert lines[4].startswith('summary: ')
    assert lines[5] == '---'

    # Knowledge base search automatically retrieves local distilled knowledge for 'demo', never leaks to 'g2'
    hits_demo, ctx_demo = knowledge_base.search('Codex TUN代理 Reconnecting 怎么修', group_id='demo')
    hits_g2, _ = knowledge_base.search('Codex TUN代理 Reconnecting 怎么修', group_id='g2')
    assert any(h['category'] == '群聊自动沉淀知识' for h in hits_demo)
    assert '开启 TUN 模式' in ctx_demo
    assert not any(h['category'] == '群聊自动沉淀知识' for h in hits_g2)

    # Local-first resilience: even if kb_dir points to unmounted/missing cloud drive, auto knowledge still works
    core.save_config({'kb_dir': 'Z:/nonexistent_cloud_drive_path'})
    hits_offline, ctx_offline = knowledge_base.search('TUN代理 Reconnecting', group_id='demo')
    assert any(h['category'] == '群聊自动沉淀知识' for h in hits_offline)
    assert '开启 TUN 模式' in ctx_offline

    # Second run with same exact content -> deduplicated (0 added, 0 merged)
    core.ingest('demo', [
        dict(id='m2', sender='群友乙', sender_id='wxid_b', timestamp=t0 + 120,
             text='补充一个 Codex Reconnecting 排障经验，关闭 HTTP/2 代理也有帮助'),
    ], trusted_source=True)

    res_dup = knowledge_distill.distill_group('demo', force=True, now_ts=t0 + 180, llm_fn=fake_llm_first)
    assert res_dup['added'] == 0 and res_dup['merged'] == 0 and res_dup['deduped'] == 1

    # Third run with similar title + new actionable point -> merged in place without spawning duplicate file
    core.ingest('demo', [
        dict(id='m3', sender='群友丙', sender_id='wxid_c', timestamp=t0 + 240,
             text='如果开了 TUN 还连不上 Codex，把 DNS 改到 1.1.1.1 或关掉系统代理冲突项就行'),
    ], trusted_source=True)

    def fake_llm_merge(sys_prompt, user_prompt, max_tokens=2200):
        return json.dumps({
            'entries': [
                {
                    'module': '报错排查指南',
                    'title': 'Codex CLI 卡 Reconnecting 与 403 排障指南',
                    'tags': ['Codex', 'DNS', '排障'],
                    'summary': '开启 TUN 虚拟网卡、排查代理冲突并调整 DNS 可解决 Codex 持续重连。',
                    'content': '3. 若开启 TUN 仍重连，关闭系统代理冲突项并将 DNS 切换为 1.1.1.1。',
                }
            ]
        }, ensure_ascii=False)

    res_merge = knowledge_distill.distill_group('demo', force=True, now_ts=t0 + 300, llm_fn=fake_llm_merge)
    assert res_merge['added'] == 0 and res_merge['merged'] == 1
    merged_md = md_path.read_text(encoding='utf-8')
    assert '开启 TUN 模式' in merged_md
    assert '1.1.1.1' in merged_md
    assert 'DNS' in merged_md.splitlines()[2]
    assert len(list((core.DATA / 'knowledge_auto' / 'demo').glob('*.md'))) == 1


# ---------------------------------------------------------------------------
# 2. X / Web High-Heat AI New Tools Restrained Brief (ai_tool_radar)
# ---------------------------------------------------------------------------

def test_ai_radar_defaults_preview_only_150_char_limit_and_48h_dedup():
    cfg = core.config()
    assert cfg['kb_auto_enabled'] is True
    assert cfg['ai_radar_enabled'] is True
    assert cfg['ai_radar_auto_send'] is False
    assert cfg['ai_radar_interval_sec'] == 172800

    fake_sources = [
        {'title': 'GitHub - demo/study-cards: AI study cards', 'snippet': 'Turn lecture notes into flashcards.', 'url': 'https://github.com/demo/study-cards', 'date': '2026-12-28', 'source': 'web_search'},
        {'title': 'Cursor 1.2 ships background subagents', 'snippet': 'Parallel tasks with diff preview.', 'url': 'https://example.com/cursor-1-2', 'date': '2026-12-29', 'source': 'web_news'},
        {'title': 'Claude Code adds local hook guardrails', 'snippet': 'Pre-tool hooks for safer runs.', 'url': 'https://example.com/claude-hooks', 'date': '2026-12-29', 'source': 'web_news'},
    ]

    long_desc = '这是一个故意写得非常非常长的测试条目描述，用来验证代码层强制截断逻辑不会让单条短报超过一百五十个字，哪怕模型一时失控吐出了一大段带 Markdown **加粗** 和 [旺柴] 表情码的废话，最终也必须被干净压缩在严格限制以内，确保发在微信群里克制不刷屏，大家扫一眼就能抓到核心重点，同时也能彻底杜绝超长推文占满手机屏幕的问题。'
    assert len(long_desc) > 150

    def fake_llm(sys_prompt, user_prompt, max_tokens=1100):
        return json.dumps({
            'items': [
                {'name': 'study-cards', 'line': long_desc, 'url': 'https://github.com/demo/study-cards'},
                {'name': 'Cursor 后台子代理', 'line': 'Cursor 更新支持并行后台子代理跑任务，改完直接给 diff 预览，适合同时修多个独立小需求。', 'url': 'https://example.com/cursor-1-2'},
                {'name': 'Claude Code Hooks', 'line': 'Claude Code 新增本地工具调用前钩子，可自动拦危险命令或自动跑测试，工程安全感提升明显。', 'url': 'https://example.com/claude-hooks'},
            ]
        }, ensure_ascii=False)

    t0 = core.timestamp('2026-12-29T12:00:00+08:00')
    res = ai_radar.generate_once(now_ts=t0, search_fn=lambda: fake_sources, llm_fn=fake_llm)
    assert res['skipped'] is False
    assert res['status'] == 'preview'
    assert res['queued_groups'] == 0
    assert 3 <= len(res['items']) <= 5
    for item in res['items']:
        assert len(item['line']) <= 150
        assert '[旺柴]' not in item['line']
        assert '**' not in item['line']

    # Default ai_radar_auto_send=False must NEVER enqueue into outbox
    with core.db() as c:
        assert c.execute("SELECT count(*) FROM outbox WHERE kind='ai_radar'").fetchone()[0] == 0

    # Running again within 48h with same content is deduplicated
    res_dup = ai_radar.generate_once(now_ts=t0 + 3600, search_fn=lambda: fake_sources, llm_fn=fake_llm)
    assert res_dup['skipped'] is True and res_dup['reason'] == 'duplicate_recent_brief'


def test_ai_radar_send_guard_rate_limit_and_auto_send_revocation(monkeypatch):
    t0 = int(core.now().timestamp())
    fake_sources = [dict(title=title, url='https://example.com/' + key) for key, title in
                    [('a', 'AI code search'), ('b', 'PDF exporter'), ('c', 'Lecture notes')]]
    fake_llm = lambda *a, **k: json.dumps({
        'items': [
            {'name': 'ToolA', 'url': 'https://example.com/a', 'line': 'ToolA：轻量本地命令行代码检索工具，免配置直接索引仓库。'},
            {'name': 'ToolB', 'url': 'https://example.com/b', 'line': 'ToolB：开源 PDF 转 Markdown 插件，对公式和表格保留更稳。'},
            {'name': 'ToolC', 'url': 'https://example.com/c', 'line': 'ToolC：课堂录音可以转成带时间戳的笔记，方便复习。'},
        ]
    }, ensure_ascii=False)

    # 1. Hit per-group hourly limit -> send_guard blocks auto-send and records audit ledger
    core.save_config({
        'ai_radar_auto_send': True,
        'ai_radar_group_ids': ['demo'],
        'send_global_hourly_limit': 30,
        'send_group_hourly_limit': 1,
        'send_dedup_window_sec': 300,
    })
    send_guard.record_send('demo', '此前已发过一条消息', status='sent', kind='answer', now_ts=t0 - 10)
    res_blocked = ai_radar.generate_once(now_ts=t0, search_fn=lambda: fake_sources, llm_fn=fake_llm, force=True)
    assert res_blocked['status'] == 'blocked'
    assert res_blocked['guard_status'] == 'blocked_rate'
    with core.db() as c:
        assert c.execute("SELECT count(*) FROM outbox WHERE kind='ai_radar'").fetchone()[0] == 0

    # 2. Lift limit -> auto-send queues into outbox; if switched off before delivery, transport revokes draft
    core.save_config({'send_group_hourly_limit': 12})
    res_queued = ai_radar.generate_once(now_ts=t0 + 10, search_fn=lambda: fake_sources, llm_fn=fake_llm, force=True)
    assert res_queued['status'] == 'queued' and res_queued['queued_groups'] == 1
    core.save_config({'ai_radar_auto_send': False})
    monkeypatch.setattr(transport, 'send_once', lambda *a: pytest.fail('disabled ai_radar draft must be revoked'))
    transport.deliver_pending()
    with core.db() as c:
        assert c.execute("SELECT status FROM outbox WHERE kind='ai_radar'").fetchone()[0] == 'cancelled'


# ---------------------------------------------------------------------------
# 3. Standalone Scheduler Isolation & Web API Contracts
# ---------------------------------------------------------------------------

def test_standalone_scheduler_registers_and_isolates_new_jobs():
    sched = task_scheduler.StandaloneScheduler(max_failures_default=5)
    old_sched = task_scheduler.SCHEDULER
    task_scheduler.SCHEDULER = sched
    try:
        connectors.register_standalone_jobs()
        names = {j['name'] for j in sched.status()}
        assert {'codex_reset_watch', 'kb_auto_distill', 'ai_tool_radar'}.issubset(names)

        # Trip ai_tool_radar circuit breaker independently without affecting kb_auto_distill
        sched._jobs['ai_tool_radar']['fn'] = lambda: (_ for _ in ()).throw(RuntimeError('search down'))
        sched._jobs['kb_auto_distill']['fn'] = lambda: {'ok': True}
        core.save_config({'codex_watch_enabled': False, 'kb_auto_enabled': True, 'ai_radar_enabled': True})

        t = 1_767_000_000
        for i in range(5):
            sched.run_job('ai_tool_radar', now_ts=t + i * 60)
        assert sched.status('ai_tool_radar')['circuit_open'] == 1
        r_kb = sched.run_job('kb_auto_distill', now_ts=t + 400)
        assert r_kb['ok'] is True
        assert sched.status('kb_auto_distill')['circuit_open'] == 0
    finally:
        task_scheduler.SCHEDULER = old_sched


def test_web_api_kb_auto_and_ai_radar_validation_and_state():
    client = web_app.app.test_client()
    base = 'http://127.0.0.1:8765'
    headers = {'X-Local-Token': web_app.TOKEN}

    # Invalid configs rejected with 400
    assert client.post('/api/config', base_url=base, headers=headers, json={'kb_auto_dir': '../escape'}).status_code == 400
    assert client.post('/api/config', base_url=base, headers=headers, json={'ai_radar_cron': 'bad-cron'}).status_code == 400
    assert client.post('/api/config', base_url=base, headers=headers, json={'ai_radar_max_items': 9}).status_code == 400
    assert client.post('/api/config', base_url=base, headers=headers, json={'ai_radar_auto_send': 'yes'}).status_code == 400

    # Valid configs accepted
    assert client.post('/api/config', base_url=base, headers=headers, json={
        'kb_auto_enabled': True,
        'kb_auto_interval_sec': 14400,
        'ai_radar_enabled': True,
        'ai_radar_auto_send': False,
        'ai_radar_interval_sec': 172800,
        'ai_radar_max_items': 4,
    }).status_code == 200

    st = client.get('/api/state', base_url=base, headers=headers)
    assert st.status_code == 200
    data = st.get_json()
    assert 'kb_auto' in data and data['kb_auto']['job']['name'] == 'kb_auto_distill'
    assert 'ai_radar' in data and data['ai_radar']['job']['name'] == 'ai_tool_radar'
    assert data['config']['ai_radar_auto_send'] is False
