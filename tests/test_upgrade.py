import json
import logging
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests

import ai_radar
import app
import core
import knowledge_base
import message_events
import radar_sources as feeds
import supervisor


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'DATA', tmp_path)
    core.init_db()
    kb = tmp_path / 'kb'
    kb.mkdir()
    core.save_config({'paused': False, 'bot_id': 'self', 'kb_dir': str(kb)})
    with core.db() as c:
        c.execute("UPDATE groups SET reply_enabled=1,live_after=1")
    return kb


@pytest.mark.parametrize('code,retry', [(401, False), (403, False), (429, True), (503, True), (408, True)])
def test_classification(code, retry):
    with pytest.raises(core.UpstreamError) as exc:
        core.check_response(SimpleNamespace(ok=False, status_code=code, headers={'Retry-After': '19'}))
    assert exc.value.transient is retry and exc.value.retry_after == 19
    assert str(code) in str(exc.value)


def test_timeout_no_response_body_or_credentials(monkeypatch):
    monkeypatch.setattr(core, 'llm_credentials', lambda: ('https://example.org', 'demo', 'fake'))
    def timeout(*args, **kwargs):
        raise requests.Timeout('sensitive')
    monkeypatch.setattr(core.requests, 'post', timeout)
    with pytest.raises(core.UpstreamError, match='超时') as error:
        core.llm('a', 'b')
    assert error.value.transient and 'sensitive' not in str(error.value)


def enqueue():
    return core.ingest('demo', [dict(id='q', sender='a', mentions=['self'], text='你好',
                        timestamp=core.now().isoformat())], enqueue=True, trusted_source=True)[0]


@pytest.mark.parametrize('failures', [1, 3])
def test_retry_budget_and_idempotent_draft(monkeypatch, failures):
    calls = []
    def answer(*args, **kwargs):
        calls.append(1)
        if len(calls) <= failures:
            raise core.UpstreamError('限流', True, 45)
        return {'answer': '你好'}
    monkeypatch.setattr(core, 'answer', answer)
    mid = enqueue()
    for attempt in range(min(3, failures + 1)):
        now = int(core.now().timestamp())
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: message_events.worker(), range(2)))
        with core.db() as c:
            job = c.execute('SELECT * FROM incoming_jobs WHERE message_id=?', (mid,)).fetchone()
            if attempt < min(2, failures):
                assert job['state'] == 'queued' and job['ready_at'] >= now + 45
                assert job['retries'] == attempt + 1
                assert not c.execute('SELECT 1 FROM outbox').fetchone()
                c.execute('UPDATE incoming_jobs SET ready_at=0')
            else:
                assert job['state'] == 'done'
                assert c.execute('SELECT count(*) FROM outbox').fetchone()[0] == int(failures == 1)
    assert len(calls) == min(3, failures + 1)


def test_rotate_and_missing_workers(tmp_path, monkeypatch):
    handler = app.server_log(tmp_path / 'server.log', 100)
    try:
        for i in range(10):
            handler.emit(logging.makeLogRecord(dict(msg='a' * 80)))
        assert len(list(tmp_path.glob('server.log*'))) == 4
    finally:
        handler.close()
    monkeypatch.setattr(supervisor.SUPERVISOR, 'snapshot', lambda: dict(healthy=True, degraded=False, threads={}))
    monkeypatch.setattr(supervisor, 'wechat_running', lambda: True)
    data = app.app.test_client().get('/api/health', base_url='http://127.0.0.1:8765').get_json()
    assert data['degraded'] and not data['healthy']


@pytest.mark.parametrize('question,expected', [('你好！','smalltalk'), ('然后呢？','followup')])
def test_fast_path(question, expected, monkeypatch):
    monkeypatch.setattr(core, 'llm', lambda *a, **kw: pytest.fail('planner unnecessary'))
    plan = core.plan_context(question, [])
    assert plan['intent'] == expected and not plan['use_web'] and not plan['use_kb']


def test_restrict_history_live_and_bad_planner(monkeypatch):
    monkeypatch.setattr(core, 'llm', lambda *a, **k: '{"mode":"chat","use_web":true,"use_kb":true}')
    result = core.answer('demo', '群里谁发过工具链接？')
    assert result['plan']['mode'] == 'search' and '没在' in result['answer']
    assert not result['plan']['use_web'] and not result['plan']['use_kb']
    monkeypatch.setattr(core, 'llm', lambda *a, **k: 'bad')
    assert core.plan_context('Codex 最新版本', [])['use_web']
    assert not core.plan_context('不用联网查最新版本', [])['use_web']
    assert core.plan_context('总结最近30条', [])['count'] == 30
    assert core.plan_context('回顾昨天群聊', [])['mode'] == 'time_range'


def test_entity_and_scope(isolated):
    text = '# 安装\nClaude CLI 运行说明'
    for filename in ('a.md', 'b.md'):
        (isolated / filename).write_text(text, 'utf8')
    (isolated / 'c.md').write_text('# 安装\nrapid 快速安装说明', 'utf8')
    other = isolated / '11-群聊做梦记忆' / 'other'
    other.mkdir(parents=True)
    (other / 'a.md').write_text('# Claude\n隔离标志', 'utf8')
    auto = core.DATA / 'knowledge_auto' / 'demo'
    auto.mkdir(parents=True)
    (auto / 'local.md').write_text('# Claude CLI\n本群沉淀', 'utf8')
    assert not knowledge_base.search('api', group_id='demo')[0]
    hits, result = knowledge_base.search('Claude CLI 安装', group_id='demo')
    assert '隔离标志' not in result and '本群沉淀' in result and result.count('运行说明') == 1
    assert hits[0]['rel'] != 'c.md'


def test_feeds():
    html = '<article><h2><a href="/demo/agent">a</a></h2><p>AI agent tools</p> 1,002 stars today</article>'
    assert next(feeds.trending(html))['heat'] == 1002
    hn = {'hits': [dict(points=32, num_comments=7, title='AI tool', url='https://example.org')]}
    assert next(feeds.hacker_news(hn))['heat'] == 39
    assert next(feeds.official('<rss><channel><item><title>AI</title></item></channel></rss>'))['title'] == 'AI'
    assert next(feeds.releases('<feed><entry><link href="a"/><title>v1</title><content>Fix</content></entry></feed>'))['url'] == 'a'


def test_rank_fresh_sources_and_canonical():
    ts = core.timestamp('2026-12-29T12:00:00+08:00')
    row = dict(title='AI tool launch', url='https://example.org/a?utm_source=test', source='hn', heat=100)
    rows = [row, dict(row, url='https://example.org/a', heat=200),
            dict(row, title='AI tool launch giveaway', url='https://example.org/b'),
            dict(row, title='AI tool release', date='2020-01-01', url='https://example.org/c'),
            dict(row, title='AI investor opinion', url='https://example.org/d'),
            dict(row, title='New Claude agent', url='https://x.com/demo/status/23?s=5')]
    ranked = feeds.rank(rows, ts)
    assert [r['url'] for r in ranked] == ['https://example.org/a', 'https://x.com/demo/status/23']
    assert ranked[0]['heat'] == 200 and ranked[1]['source'] == 'x'


def test_source_outage(monkeypatch):
    def down(*a, **k):
        raise requests.Timeout()
    monkeypatch.setattr(feeds.requests, 'get', down)
    assert feeds.collect(1, lambda: [{'title': 'fallback'}]) == [{'title': 'fallback'}]


def test_read_only_preview_never_opens_db(monkeypatch):
    core.save_config({'ai_radar_auto_send': True})
    url = 'https://github.com/demo/agent'
    extras = [dict(line='复习时把笔记变成练习题', url=url+'-notes'),
              dict(line='写报告时检索参考文献', url=url+'-papers')]
    monkeypatch.setattr(ai_radar, 'search_public_trends', lambda: [dict(title='AI agent', url=url), *extras])
    monkeypatch.setattr(core, 'db', lambda: pytest.fail('no db allowed'))
    def llm(system, prompt, **kwargs):
        assert 'local_frontier' not in prompt
        return json.dumps({'items': [dict(line='编造链接不能进入预览', url='https://example.org/fake'),
                                    dict(line='真实工具说明' * 50, url=url), dict(line='同源重复不得入选', url=url), *extras]})
    monkeypatch.setattr(core, 'llm', llm)
    result = ai_radar.preview()
    assert [x['url'] for x in result['items']] == [url, url+'-notes', url+'-papers']
    assert result['queued_groups'] == 0
    assert max(map(len, result['content'].splitlines())) <= 150
    assert result['items'][0]['url'] == url


def test_same_second_cutoff_including_neighbors():
    ts = int(core.now().timestamp())
    ids = core.ingest('demo', [dict(id=str(i), sender='a', timestamp=ts, text=f'群聊检索词 {i}') for i in range(3)])
    hits = core.retrieve('demo', '群聊检索词', before_ts=ts, exclude_id=ids[1])
    assert [r['id'] for r in hits] == ids[:1]


def test_nested_auto_dir_not_shared(isolated):
    folder = isolated / 'auto'
    (folder / 'other').mkdir(parents=True)
    (folder / 'other' / 'a.md').write_text('# 隔离标志\n隔离标志', 'utf8')
    core.save_config({'kb_auto_dir': str(folder)})
    assert knowledge_base.search('隔离标志', group_id='demo') == ([], '')
    assert knowledge_base.search('隔离标志', group_id='other')[0]


def test_parallel_brief_dedup():
    import threading
    gate = threading.Barrier(2)
    urls = [f'https://example.org/ai/{i}' for i in range(3)]
    def generate(index):
        def model(*a, **kw):
            gate.wait(timeout=4)
            return json.dumps({'items': [dict(line=('AI 功能说明' if index else '工具上手指南') * 6 + suffix, url=url)
                                         for url, suffix in zip(urls, ('学习', '办公', '创作'))]})
        return ai_radar.generate_once(now_ts=1800000000+index, search_fn=lambda: [dict(url=u) for u in urls], llm_fn=model)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(generate, range(2)))
    assert sum(r['skipped'] for r in results) == 1
    with core.db() as c:
        assert c.execute('SELECT count(*) FROM ai_radar_briefs').fetchone()[0] == 1
        assert c.execute('SELECT count(*) FROM outbox').fetchone()[0] == 0
