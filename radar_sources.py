"""Fixed public endpoints. No cookies, WeChat data, or model-generated URLs."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import math
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import requests


def plain(value):
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', value or '')).split())[:480]


def trending(page):
    for block in re.findall(r'<article\b.*?</article>', page, re.S):
        repo = re.search(r'<h2\b.*?href="/([\w.-]+/[\w.-]+)"', block, re.S)
        desc = re.search(r'<p\b[^>]*>(.*?)</p>', block, re.S)
        stars = re.search(r'([\d,]+) stars? today', plain(block))
        if repo and desc:
            yield dict(title=repo[1], snippet=plain(desc[1]), url='https://github.com/' + repo[1],
                       source='github', heat=int(stars[1].replace(',', '')) if stars else 0)


def hacker_news(data):
    for hit in data.get('hits', []):
        points = int(hit.get('points') or 0)
        if points >= 15 and hit.get('url'):
            yield dict(title=plain(hit.get('title')), url=hit['url'], date=hit.get('created_at'),
                       snippet=plain(hit.get('story_text')), source='hn',
                       heat=points + min(100, int(hit.get('num_comments') or 0)))


def official(data):
    for item in ET.fromstring(data).findall('./channel/item')[:24]:
        yield dict(title=plain(item.findtext('title')), snippet=plain(item.findtext('description')),
                   url=item.findtext('link'), date=item.findtext('pubDate'), source='official')


def releases(data):
    for entry in ET.fromstring(data).findall('{*}entry')[:8]:
        link = entry.find('{*}link')
        body = plain(entry.findtext('{*}content'))
        if link is not None and body:
            yield dict(title='Claude Code ' + plain(entry.findtext('{*}title')), snippet=body,
                       url=link.get('href'), date=entry.findtext('{*}updated'), source='official')


def collect(ts, web):
    def fetch(url):
        with requests.get(url, timeout=(3, 6), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                return b''
            return response.raw.read(2_000_000, decode_content=True)

    import json
    sources = [
        lambda: trending(fetch('https://github.com/trending?since=daily').decode('utf8')),
        lambda: hacker_news(json.loads(fetch('https://hn.algolia.com/api/v1/search?tags=story'
                                            f'&query=AI&hitsPerPage=50&numericFilters=created_at_i>{ts-7*86400}'))),
        lambda: official(fetch('https://openai.com/news/rss.xml')),
        lambda: releases(fetch('https://github.com/anthropics/claude-code/releases.atom')),
        web,
    ]

    def read(fn):
        try:
            return list(fn())
        except Exception:
            # A parser or network failure on one endpoint cannot veto the others.
            return []

    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        return [item for batch in pool.map(read, sources) for item in batch]


def canonical(url):
    try:
        p = urlsplit(str(url or '').strip())
        if (p.scheme not in ('http', 'https') or not p.hostname or '.' not in p.hostname
                or p.username or p.password or p.port not in (None, 80, 443)):
            return ''
        pairs = [(k, v) for k, v in parse_qsl(p.query)
                 if not k.lower().startswith('utm_') and k.lower() not in ('ref', 'fbclid', 'gclid')]
        host = p.hostname.lower().removeprefix('www.')
        if host in ('twitter.com', 'x.com'):
            host, pairs = 'x.com', []
        return urlunsplit((p.scheme, host, p.path.rstrip('/'), urlencode(pairs), ''))
    except ValueError:
        return ''


SPAM = re.compile(r'领券|返佣|加微|限时优惠|全网刷屏|史上最强|炸裂|融资|sponsored|affiliate|giveaway|'
                  r'万粉|私信领取|follow me|buy now|sign up now|promo code|raises? \$|funding round|top \d+ ai tools', re.I)
AI = re.compile(r'\b(ai|llms?|agents?|mcp|rag|gpt|openai|claude|codex|gemini|cursor|chatgpt|'
                r'inference|diffusion|transformers?|deepseek|anthropic|copilot)\b|大模型|人工智能|智能体', re.I)
USE = re.compile(r'cli\b|api\b|sdk\b|tool|model|agent|plugin|workflow|debug|automat|search|'
                 r'工具|开源|插件|自动化|检索|接口|工作流', re.I)
SHIP = re.compile(r'\b(?:launch|ships?\b|releas|introduc|new |adds?\b|added\b|fixed\b)|show hn|发布|上线|新增|更新', re.I)


def rank(items, ts, limit=16):
    """Quality before popularity. Cap the contribution of any one source."""
    candidates = []
    for item in items:
        url = canonical(item.get('url'))
        title = plain(item.get('title'))
        text = title + ' ' + plain(item.get('snippet'))
        if not url or not title or SPAM.search(text) or not AI.search(text):
            continue
        source = item.get('source')
        if urlsplit(url).hostname == 'x.com':
            if not re.search(r'/status/\d+', url):
                continue
            source = 'x'
        if source not in ('github', 'official') and not (SHIP.search(text) and USE.search(text)):
            continue
        score = {'official': 5, 'github': 3, 'hn': 2, 'x': 1}.get(source, 0)
        score += 3 * bool(USE.search(text)) + 2 * bool(SHIP.search(text))
        score += min(6, int(math.log2(1 + max(0, int(item.get('heat') or 0))) / 1.5))
        date = item.get('date')
        if date:
            try:
                try:
                    dt = datetime.fromisoformat(date.replace('Z', '+00:00'))
                except ValueError:
                    dt = parsedate_to_datetime(date)
                age = ts - (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
                if not -86400 <= age <= 7 * 86400:
                    continue
                score += 2 if age <= 2 * 86400 else 1
            except (TypeError, ValueError, OverflowError):
                continue
        if score >= 4:
            candidates.append(dict(item, score=score, source=source, url=url))
    seen_urls, seen_titles, counts, out = set(), set(), {}, []
    for row in sorted(candidates, key=lambda r: -r['score']):
        key = re.sub(r'\W+', '', row['title'].casefold())
        channel = row['source']
        if row['url'] in seen_urls or key in seen_titles or counts.get(channel, 0) >= 5:
            continue
        seen_titles.add(key)
        seen_urls.add(row['url'])
        counts[channel] = counts.get(channel, 0) + 1
        out.append(row)
    return out[:limit]
