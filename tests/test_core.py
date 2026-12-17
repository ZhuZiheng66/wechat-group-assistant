import json
from datetime import datetime
import pytest
import core
import connectors

@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.setattr(core,'DATA',tmp_path)
    core.init_db()
    with core.db() as c:
        c.execute("INSERT INTO groups(id,name) VALUES ('other','隔离群')")

def msg(text,mid='1',sender='甲',ts='2026-10-20T10:00:00+08:00',**kw):
    return dict(id=mid,text=text,sender=sender,timestamp=ts,**kw)

def test_import_dedup_and_group_boundary():
    assert len(core.ingest('demo',[msg('项目预算确定为一万元')]))==1
    assert not core.ingest('demo',[msg('项目预算确定为一万元')])
    core.ingest('other',[msg('项目预算确定为十万元')])
    rows=core.retrieve('demo','项目预算是多少',end=2000000000,start=0)
    assert rows and all(x['group_id']=='demo' for x in rows)
    assert '十万元' not in str(rows)

def test_import_transaction_invalid_timestamp():
    with pytest.raises(ValueError): core.ingest('demo',[msg('正常'),msg('错误','2',ts='bad')])
    with core.db() as c: assert c.execute('SELECT count(*) FROM messages').fetchone()[0]==0

def test_week_boundary():
    ref=datetime(2026,10,26,9,tzinfo=core.TZ)
    a,b=core.time_range('上周',ref)
    assert a==core.timestamp('2026-10-19T00:00:00+08:00')
    assert b==core.timestamp('2026-10-26T00:00:00+08:00')
    assert core.time_range('最近三天',ref)[0]==int(ref.timestamp())-3*86400

def test_no_evidence_can_answer_general_question(monkeypatch):
    calls=[]
    def model(system,prompt,**kw):
        calls.append((system,prompt))
        if '思考大脑' in system:
            return '{"mode":"chat","count":25,"use_kb":false,"use_web":false}'
        return '当然可以 👨‍💻\n```python\na = [1]\nprint(a[0])\n```'
    monkeypatch.setattr(core,'llm',model)
    result=core.answer('demo','写一个快速排序算法')
    assert len(calls)==2 and '只能根据提供的记录' in calls[-1][0]
    assert 'a = [1]' in result['answer'] and result['sources']==[]

def test_citations_are_from_current_group(monkeypatch):
    core.ingest('demo',[msg('项目预算一万元')])
    def fake(system,prompt,**kw):
        if '思考大脑' in system:
            return '{"mode":"search","keywords":["项目预算"],"use_kb":false,"use_web":false}'
        return '预算一万元 [1]，错误编号 [999]'
    monkeypatch.setattr(core,'llm',fake)
    result=core.answer('demo','项目预算')
    assert [s['number'] for s in result['sources']]==[1]
    assert '[1]' not in result['answer'] and '[999]' not in result['answer']

def test_clean_reply_preserves_code():
    raw='可以 👨‍💻 [26]\n```python\nx = [1]\ny = a[26]\n```\n使用 `a[26]`。\n\n依据：\n[26] 原消息'
    cleaned=core.clean_reply(raw)
    assert '依据' not in cleaned and '👨‍💻 [26]' not in cleaned
    assert 'x = [1]' in cleaned and 'y = a[26]' in cleaned and '`a[26]`' in cleaned

def test_report_covers_all_chunks_and_end_exclusive(monkeypatch):
    core.ingest('demo',[msg('项目预算'+str(i)+'。'*3000,str(i)) for i in range(14)]+[msg('不应收录','outside',ts='2026-10-26T00:00:00+08:00')])
    calls=[]
    def fake(system,prompt,*args): calls.append(prompt); return '片段总结'
    monkeypatch.setattr(core,'llm',fake)
    result=core.report('demo',core.timestamp('2026-10-19'),core.timestamp('2026-10-26'))
    combined='\n'.join(calls)
    assert all('项目预算'+str(i) in combined for i in range(14))
    assert '不应收录' not in combined
    assert result['status']=='preview'

def test_at_filter_skips_self_and_old(monkeypatch):
    core.save_config({'paused':False,'bot_id':'self'})
    with core.db() as c: c.execute("UPDATE groups SET reply_enabled=1,live_after=1 WHERE id='demo'")
    monkeypatch.setattr(core,'answer',lambda *a:pytest.fail('must not reply'))
    for m in [msg('预算',mentions=['self']),msg('预算','2',ts=core.now().isoformat(),is_self=True,mentions=['self']),msg('预算','3',ts=core.now().isoformat(),mentions=['someone-else'])]:
        for mid in core.ingest('demo',[m]): connectors.process_incoming(mid)
    with core.db() as c: assert c.execute('SELECT count(*) FROM outbox').fetchone()[0]==0

def test_real_at_only_once(monkeypatch):
    core.save_config({'paused':False,'bot_id':'self'})
    with core.db() as c: c.execute("UPDATE groups SET reply_enabled=1,live_after=1 WHERE id='demo'")
    monkeypatch.setattr(core,'answer',lambda *a,**kw:dict(answer='回答',sources=[]))
    mid=core.ingest('demo',[msg('预算',ts=core.now().isoformat(),mentions=['self'])])[0]
    connectors.process_incoming(mid);connectors.process_incoming(mid)
    with core.db() as c: assert c.execute('SELECT count(*) FROM outbox').fetchone()[0]==1


def test_ai_planner_recent_180_continuous_and_excludes_old_noise(monkeypatch):
    base_ts = core.timestamp('2026-12-16T00:00:00+08:00')
    rows = []
    # 30 old messages intentionally containing keywords "180" and "新消息"
    for i in range(30):
        rows.append(msg(f'陈年旧账180条新消息_{i}', mid=f'old_{i}', ts=base_ts + i * 60))
    # 180 recent continuous user messages + 2 bot messages that must be excluded
    recent_start = core.timestamp('2026-12-17T10:00:00+08:00')
    for i in range(180):
        rows.append(msg(f'最新讨论_{i}', mid=f'new_{i}', ts=recent_start + i * 30))
    rows.append(msg('机器人旧日报总结', mid='bot_1', ts=recent_start + 500, is_self=True))
    ask_ts = recent_start + 180 * 30 + 10
    ask_ids = core.ingest('demo', rows + [msg('@助手 总结一下最近180条新消息', mid='ask_1', ts=ask_ts)])
    ask_id = ask_ids[-1]

    captured = []
    def fake_llm(system, prompt, **kw):
        captured.append((system, prompt))
        if '思考大脑' in system:
            return '{"mode":"recent","count":180,"use_kb":false,"use_web":false}'
        return '已为你总结最近 180 条消息'
    monkeypatch.setattr(core, 'llm', fake_llm)
    res = core.answer('demo', '@助手\u2005总结一下最近180条新消息', sender='ZQH', before_ts=ask_ts, exclude_id=ask_id)
    assert res['plan']['mode'] == 'recent' and res['plan']['count'] == 180
    assert res['retrieved'] == 180
    assert res['kb_hits'] == []
    final_payload = json.loads(captured[-1][1])
    assert '最新讨论_0' in final_payload['records']
    assert '最新讨论_179' in final_payload['records']
    assert '陈年旧账180条新消息' not in final_payload['records']
    assert '机器人旧日报总结' not in final_payload['records']
    assert '总结一下最近180条新消息' not in final_payload['records']


def test_ai_planner_time_range_and_fallback(monkeypatch):
    t1 = core.timestamp('2026-12-16T23:30:00+08:00')
    t2 = core.timestamp('2026-12-17T01:15:00+08:00')
    t3 = core.timestamp('2026-12-17T14:00:00+08:00')
    core.ingest('demo', [
        msg('午夜讨论A', mid='m1', ts=t1),
        msg('午夜讨论B', mid='m2', ts=t2),
        msg('下午讨论C', mid='m3', ts=t3),
    ])
    captured = []
    def fake_range(system, prompt, **kw):
        captured.append((system, prompt))
        if '思考大脑' in system:
            return '{"mode":"time_range","start":"2026-12-16T23:00:00+08:00","end":"2026-12-17T02:00:00+08:00","use_kb":false,"use_web":false}'
        return '午夜讨论总结'
    monkeypatch.setattr(core, 'llm', fake_range)
    res = core.answer('demo', '帮我回顾昨晚11点到凌晨2点聊了啥')
    payload = json.loads(captured[-1][1])
    assert '午夜讨论A' in payload['records'] and '午夜讨论B' in payload['records']
    assert '下午讨论C' not in payload['records']
    assert res['kb_hits'] == []

    # Invalid planner JSON falls back safely without crashing, keeps recent chat context and disables web
    monkeypatch.setattr(core, 'llm', lambda s, p, **kw: '不是JSON' if '思考大脑' in s else '兜底正常回复')
    res2 = core.answer('demo', '刚刚聊啥呢')
    assert res2['plan']['fallback'] is True
    assert res2['plan']['use_web'] is False
    assert res2['answer'] == '兜底正常回复'


def test_codex_review_guards_bool_same_second_and_chunk_tolerance(monkeypatch):
    # Guard 1: string "false" must NOT coerce to True; summary modes force use_kb=False and use_web=False
    assert core._parse_bool('false', True) is False
    assert core._parse_bool('true', False) is True
    monkeypatch.setattr(core, 'llm', lambda s, p, **kw: '{"mode":"recent","count":50,"use_kb":"true","use_web":"true"}')
    plan = core.plan_context('总结最近50条', [])
    assert plan['use_kb'] is False and plan['use_web'] is False

    monkeypatch.setattr(core, 'llm', lambda s, p, **kw: '{"mode":"chat","use_kb":"false","use_web":"false"}')
    plan_chat = core.plan_context('你好', [])
    assert plan_chat['use_kb'] is False and plan_chat['use_web'] is False

    # Guard 2: same-second ordering excludes messages inserted after the asking message
    ts = core.timestamp('2026-12-17T15:00:00+08:00')
    ids = core.ingest('demo', [
        msg('同秒前一条', mid='s1', ts=ts),
        msg('同秒提问本条', mid='s2', ts=ts),
        msg('同秒后一条', mid='s3', ts=ts),
    ])
    rows = core.recent_messages('demo', limit=10, before_ts=ts, exclude_id=ids[1], include_bot=False)
    texts = [r['text'] for r in rows]
    assert '同秒前一条' in texts and '同秒提问本条' not in texts and '同秒后一条' not in texts

    # Guard 3: overlong message tail is not silently dropped and partial chunk failure still succeeds
    long_body = '前文' * 1500 + 'TAIL_MARKER_XYZ'
    long_rows = [dict(id='l1', sender='甲', ts=ts, text=long_body), dict(id='l2', sender='乙', ts=ts + 1, text='第二条' * 7000)]
    calls = {'n': 0}
    def flaky_chunk(system, prompt, **kw):
        calls['n'] += 1
        if calls['n'] <= 2:
            raise ValueError('temporary timeout')
        return '成功分段:' + ('含尾部' if 'TAIL_MARKER_XYZ' in prompt else '其他')
    monkeypatch.setattr(core, 'llm', flaky_chunk)
    out = core._summarize_long_rows(long_rows, '总结')
    assert '本段归纳超时' in out and '成功分段:' in out

def test_scheduler_once_and_preview(monkeypatch):
    core.save_config({'paused':False})
    core.ingest('demo',[msg('周五上线')])
    monkeypatch.setattr(core,'llm',lambda *a:'周报')
    ref=datetime(2026,10,26,9,1,tzinfo=core.TZ)
    connectors.scheduler_tick(ref);connectors.scheduler_tick(ref)
    with core.db() as c:
        assert c.execute('SELECT count(*) FROM reports').fetchone()[0]==1
        assert c.execute('SELECT status FROM reports').fetchone()[0]=='preview'

def test_http_guards():
    import app
    client=app.app.test_client(); base='http://127.0.0.1:8765'
    assert client.get('/api/state',base_url=base).status_code==403
    headers={'X-Local-Token':app.TOKEN}
    assert client.get('/api/state',base_url=base,headers=headers).status_code==200
    assert client.post('/api/config',base_url=base,headers=headers|{'Origin':'https://evil.test'},json={'paused':False}).status_code==403
    assert client.get('/',base_url='http://evil.test:8765').status_code==403
    assert client.post('/api/groups',base_url=base,headers=headers,json={'name':'群','weekly_send':True}).status_code==400
