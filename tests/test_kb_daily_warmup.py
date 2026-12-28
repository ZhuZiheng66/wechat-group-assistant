from datetime import datetime, timedelta
import pytest
import core
import connectors
import knowledge_base
import quoted_images
import transport
import app as web_app


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'DATA', tmp_path / 'private')
    core.DATA.mkdir(parents=True, exist_ok=True)
    kb = tmp_path / 'kb'
    (kb / '08-我的原创攻略').mkdir(parents=True)
    (kb / '09-每日精华总结').mkdir(parents=True)
    (kb / '10-前沿素材收件箱').mkdir(parents=True)
    (kb / '01-高频问题FAQ总表.md').write_text(
        '# FAQ\n\n## Antigravity 改区\n普通攻略建议改到美国区或日本区。\n',
        encoding='utf-8',
    )
    (kb / '08-我的原创攻略' / '独家改区.md').write_text(
        '# 独家改区\n\n## Antigravity 改区实战\n群主亲测改日本区填 study and work 话术一小时必过。\n',
        encoding='utf-8',
    )
    (kb / '10-前沿素材收件箱' / '2026-12-16_X前沿精选.md').write_text(
        '# X前沿\n\n## 1. gemini-web-bot 开源\n零依赖 MCP 把 Gemini 网页第二份额度接进 Antigravity。\n',
        encoding='utf-8',
    )
    (kb / '10-前沿素材收件箱' / 'GrokBot-每日X前沿Routine提示词.md').write_text(
        '# 提示词模板\n不应被当成真实前沿素材检索。\n',
        encoding='utf-8',
    )
    core.init_db()
    with core.db() as c:
        c.execute("INSERT INTO groups(id,name,remote_id,enabled,reply_enabled,live_after) VALUES ('other','隔离群','other@chatroom',1,1,1)")
        c.execute("UPDATE groups SET remote_id='demo@chatroom',reply_enabled=1,live_after=1 WHERE id='demo'")
    core.save_config({'kb_dir': str(kb), 'paused': False, 'bot_id': 'self'})
    return kb


def test_kb_priority_and_skip_templates(isolated):
    hits, text = knowledge_base.search('Antigravity 改区怎么过', group_id='demo')
    assert hits and hits[0]['category'].startswith('群主原创攻略')
    assert '一小时必过' in text
    st = knowledge_base.status()
    assert st['doc_count'] == 3
    frontier = knowledge_base.recent_frontier(days=3)
    assert 'gemini-web-bot' in frontier
    assert '不应被当成真实前沿素材' not in frontier


def test_daily_summary_group_isolation(isolated, monkeypatch):
    # A群日报导出后，绝不能被B群检索到（BLOCK 6 回归防线）
    knowledge_base.save_daily_summary('2026-12-16', 'demo', '示例群', '今天内部决定暗语叫火星西瓜派')
    hits_demo, _ = knowledge_base.search('火星西瓜派', group_id='demo')
    hits_other, _ = knowledge_base.search('火星西瓜派', group_id='other')
    assert hits_demo and not hits_other


def test_answer_injects_knowledge_context(monkeypatch):
    seen = []
    def fake_llm(system, prompt, **kw):
        seen.append((system, prompt))
        if '思考大脑' in system:
            return '{"mode":"chat","count":25,"use_kb":true,"use_web":false}'
        return '改日本区填那句英文话术就行 [旺柴]'
    monkeypatch.setattr(core, 'llm', fake_llm)
    res = core.answer('demo', 'Antigravity 改区一直不过怎么办')
    assert res['kb_hits']
    assert '一小时必过' in seen[-1][1]
    assert '改日本区' in res['answer']


def test_daily_report_and_scheduler_not_swallowed_by_preview(isolated, monkeypatch):
    # BLOCK 5 回归：先手动生成预览，不吞掉晚间定时日报自动入队；且超长内容不会卡死队列（BLOCK 3）
    ref = datetime(2026, 12, 16, 22, 35, tzinfo=core.TZ)
    core.ingest('demo', [dict(id='d1', text='今天实测 6.3 Astra 写代码很稳', sender='群友A', timestamp='2026-12-16T14:00:00+08:00')])
    monkeypatch.setattr(core, 'llm', lambda *a, **kw: '超长内容' * 600)
    rep = core.daily_report('demo', '2026-12-16', reference=ref)
    assert len(rep['content']) <= 1750
    md_files = list((isolated / '09-每日精华总结' / 'demo').glob('2026-12-16_*.md'))
    assert len(md_files) == 1

    core.save_config({'daily_enabled': True, 'daily_send': True, 'daily_time': '22:30'})
    connectors.scheduler_tick(ref)
    connectors.scheduler_tick(ref)
    with core.db() as c:
        outs = c.execute("SELECT * FROM outbox WHERE kind='daily'").fetchall()
        assert len(outs) == 1 and len(outs[0]['content']) <= 1750


def test_outbox_revokes_disabled_or_oversized_or_expired(monkeypatch):
    # BLOCK 1 & BLOCK 3 回归：关掉开关/跨天过期/超长毒消息均被自动撤销或标失败，不卡死后续正常答疑
    core.save_config({'paused': False, 'transport': 'foreground_ocr', 'daily_send': False, 'warmup_enabled': True, 'warmup_send': False})
    yesterday = (core.now() - timedelta(days=1)).isoformat()
    now_iso = core.now().isoformat()
    with core.db() as c:
        c.execute("INSERT INTO outbox(group_id,content,kind,ref,created) VALUES ('demo',?,'answer','big',?)", ('长'*1900, now_iso))
        c.execute("INSERT INTO outbox(group_id,content,kind,ref,created) VALUES ('demo','日报','daily','d1',?)", (now_iso,))
        c.execute("INSERT INTO outbox(group_id,content,kind,ref,created) VALUES ('demo','过期暖群','warmup_manual','w1',?)", (yesterday,))
        c.execute("INSERT INTO outbox(group_id,content,kind,ref,created) VALUES ('demo','正常答疑','answer','ok1',?)", (now_iso,))
    sent = []
    monkeypatch.setattr(transport, 'send_once', lambda g, txt: sent.append(txt) or True)
    monkeypatch.setattr(transport.time, 'sleep', lambda *a: None)
    import local_source
    ts = int(core.now().timestamp())
    monkeypatch.setattr(local_source, 'read_group', lambda g: {'rows': [dict(id='s', text='正常答疑', sender='self', is_self=True, timestamp=ts)]})
    transport.deliver_pending()
    assert sent == ['正常答疑']
    with core.db() as c:
        st = {r['ref']: r['status'] for r in c.execute('SELECT ref,status FROM outbox')}
        assert st == {'big': 'failed', 'd1': 'cancelled', 'w1': 'cancelled', 'ok1': 'sent'}


def test_warmup_once_per_day_and_hash_guard(monkeypatch):
    # BLOCK 4 回归：暖群每天最多1次，且人工确认必须校验 content_hash
    core.ingest('demo', [dict(id='w1', text='Plus 合并后额度咋样', sender='群友B', timestamp=(core.now() - timedelta(hours=7)).isoformat())])
    monkeypatch.setattr(core, 'llm', lambda *a, **kw: '刚看到 X 上出了个 gemini-web-bot，大家合并额度后 Plus 够用不')
    w = core.generate_warmup('demo', force=False)
    client = web_app.app.test_client()
    base = 'http://127.0.0.1:8765'
    headers = {'X-Local-Token': web_app.TOKEN}
    assert client.post('/api/warmup/queue', base_url=base, headers=headers, json={'warmup_id': w['id'], 'content_hash': 'wrong'}).status_code == 400
    assert client.post('/api/warmup/queue', base_url=base, headers=headers, json={'warmup_id': w['id'], 'content_hash': w['content_hash']}).status_code == 200
    # 入队后同日禁止再次覆盖生成或重复入队
    with pytest.raises(ValueError):
        core.generate_warmup('demo', force=True)
    assert client.post('/api/warmup/queue', base_url=base, headers=headers, json={'warmup_id': w['id'], 'content_hash': w['content_hash']}).status_code == 400


def test_recent_image_only_when_requested_and_graceful_fallback(monkeypatch):
    # BLOCK 8 & BLOCK 9 回归：无关问题不乱带图；视觉失败回退纯文本；普通“总结今天Python更新”不误触全群日报
    mid_no_img = core.ingest('demo', [dict(
        id='q_text', text='总结一下今天发布的 Python 更新', sender='群友C', sender_id='wxid_c',
        timestamp=core.now().isoformat(), mentions=['self'],
    )])[0]
    monkeypatch.setattr(quoted_images, 'load_recent_by_sender', lambda *a, **kw: pytest.fail('should not fetch image'))
    monkeypatch.setattr(core, 'daily_report', lambda *a, **kw: pytest.fail('should not trigger group daily report'))
    monkeypatch.setattr(core, 'answer', lambda gid, q, **kw: {'answer': 'Python 更新要点'})
    connectors.process_incoming(mid_no_img)

    mid_img = core.ingest('demo', [dict(
        id='q_img', text='帮我看看上面这张报错截图怎么修', sender='群友C', sender_id='wxid_c',
        timestamp=core.now().isoformat(), mentions=['self'],
    )])[0]
    fake_pic = {'url': 'data:image/jpeg;base64,abc', 'description': 'recent screenshot'}
    monkeypatch.setattr(quoted_images, 'load_recent_by_sender', lambda gid, sid, ts, window_sec=90: fake_pic if sid == 'wxid_c' else None)
    calls = []
    def flaky_answer(gid, q, **kw):
        calls.append(kw)
        if 'image' in kw:
            raise ValueError('vision model temporarily failed')
        return {'answer': '降级纯文本排查建议'}
    monkeypatch.setattr(core, 'answer', flaky_answer)
    connectors.process_incoming(mid_img)
    assert len(calls) == 2
    assert calls[0].get('image') == fake_pic and 'image' not in calls[1]
    assert calls[0].get('sender') == '群友C' and calls[1].get('exclude_id') == mid_img


def test_http_guards_and_duplicate_remote_id(isolated):
    # BLOCK 2 & 建议1 回归：重复 remote_id 拒绝；时间补零规范化；非法类型返 400
    client = web_app.app.test_client()
    base = 'http://127.0.0.1:8765'
    headers = {'X-Local-Token': web_app.TOKEN}
    assert client.post('/api/groups', base_url=base, headers=headers, json={'name': '克隆群', 'remote_id': 'demo@chatroom'}).status_code == 400
    assert client.post('/api/config', base_url=base, headers=headers, json={'warmup_idle_hours': False}).status_code == 400
    assert client.post('/api/config', base_url=base, headers=headers, json={'warmup_start_hour': 22, 'warmup_end_hour': 10}).status_code == 400
    assert client.post('/api/config', base_url=base, headers=headers, json={'daily_time': '9:30'}).status_code == 200
    assert core.config()['daily_time'] == '09:30'
    assert client.post('/api/config', base_url=base, headers=headers, json={'kb_dir': '../bad'}).status_code == 400
