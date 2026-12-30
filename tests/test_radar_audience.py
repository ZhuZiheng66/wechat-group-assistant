"""Student-facing radar. Fixtures are synthetic and never call a live sender."""
import json

import pytest

import ai_radar
import core
import radar_sources as feeds


def candidate(key, title, snippet='', source='github', heat=0):
    return dict(url=f'https://example.org/{key}', title=title, snippet=snippet, source=source, heat=heat)


@pytest.mark.parametrize('title', [
    '聚合多家大模型免费 /v1 API 统一接口网关',
    'OpenAI-compatible API gateway for students',
    'AI model router for backend inference',
    'AI agent runtime experiments',
    'AI 纯后端路由和底层运行时实验',
    'AI Kubernetes observability for SRE',
    'MCP 协议层实现与运维平台',
    'Unified LLM API for free model endpoints',
])
def test_infrastructure_never_wins_by_popularity(title):
    assert not feeds.rank([candidate('infra', title, heat=10**7)], 0)


def test_practical_tools_and_mainstream_news_beat_specialist_topics():
    rows = [
        candidate('infra', 'AI API gateway', heat=10**7),
        candidate('specialist', 'AI backend SDK tool release', heat=10**6),
        candidate('notes', 'AI浏览器插件把课堂笔记变成复习卡片', '也可以填自己的 API Key'),
        candidate('papers', 'AI desktop app for academic papers', 'Find citations and summarize PDFs'),
        candidate('model', 'OpenAI发布新模型', 'ChatGPT 可以读图', 'web'),
        candidate('feature', 'Gemini rolls out voice mode', source='hn'),
    ]
    ranked = feeds.rank(rows, 0)
    scores = {i['url'].split('/')[-1]: i['score'] for i in ranked}
    assert 'infra' not in scores
    assert min(scores[k] for k in ('notes', 'papers', 'model', 'feature')) > scores['specialist']
    assert {i['category'] for i in ranked[:4]} == {'学习与日常工具', '主流模型与产品动态'}


@pytest.mark.parametrize('count', [2, 3, 5, 7])
def test_prompt_and_output_gates(monkeypatch, count):
    monkeypatch.setattr(core, 'config', lambda: {'ai_radar_auto_send': True, 'ai_radar_max_items': 5})
    monkeypatch.setattr(core, 'db', lambda: pytest.fail('preview cannot use a database'))
    rows = [candidate(str(i), 'AI 学习笔记') for i in range(count)]
    rows += [candidate('bad', 'AI API gateway'), candidate('other', 'AI 课堂转写')]

    def model(system, prompt, **kwargs):
        assert '大学生' in system and '大白话' in system and 'API 网关' in system
        assert 'https://example.org/bad' not in prompt
        lines = [dict(url=rows[-1]['url'], line='聚合多家大模型免费 /v1 API 统一接口网关')]
        lines += [dict(url=row['url'], line='示例' + chr(65+i) + '，课堂录音转成笔记。' * 24)
                  for i, row in enumerate(rows[:count])]
        return json.dumps({'items': lines}, ensure_ascii=False)

    result = ai_radar.generate_once(read_only=True, search_fn=lambda: rows, llm_fn=model)
    assert not result['queued_groups'] and '网关' not in result['content']
    if count < 3:
        assert result['skipped'] and not result['items']
    else:
        assert len(result['items']) == min(5, count)
        assert all(len(line) <= 150 for line in result['content'].splitlines())


def test_sparse_sources_skip_model_and_queue(monkeypatch):
    monkeypatch.setattr(core, 'config', lambda: {'ai_radar_auto_send': True})
    monkeypatch.setattr(core, 'db', lambda: pytest.fail('no writes for skipped brief'))
    result = ai_radar.generate_once(force=True, search_fn=lambda: [candidate('one', 'AI 笔记')],
                                   llm_fn=lambda *a, **k: pytest.fail('not enough sources'))
    assert result['skipped'] and result['queued_groups'] == 0 and not result['items']


def test_news_about_students_and_report_attachments_are_not_tools():
    rows = [
        candidate('essay', 'A former student told me a story about AI', source='hn', heat=500),
        candidate('finance', 'AI investment tracker report [PDF]', source='hn', heat=700),
        candidate('extension', 'AI browser extension to summarize lecture PDFs', source='web'),
    ]
    assert [x['url'] for x in feeds.rank(rows, 0)] == [rows[-1]['url']]
    assert feeds.audience_fit('Add Claude plugins to search academic papers')[0] == '学习与日常工具'
