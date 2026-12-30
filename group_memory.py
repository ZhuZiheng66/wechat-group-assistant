"""Allowlisted aggregate statistics only. No model, bridge, outbox or network."""
from collections import Counter
from hashlib import sha256
import json
import re

TOPICS = {
    'AI 编程': r'codex|cursor|copilot|claude code|编程|代码',
    '模型使用': r'chatgpt|大模型|gemini|claude|deepseek|智能体|agent',
    '接口配置': r'\bapi\b|接口|密钥|额度',
    '知识检索': r'知识库|向量|\brag\b|检索',
    '提示词': r'提示词|prompt',
    '本地部署': r'部署|ollama|显存|环境配置',
}
PREFERENCES = {'简明': r'简单说|简短一点|讲重点', '分步': r'一步一步|分步骤', '示例': r'举个例子|给个示例'}
SCHEMA = """
CREATE TABLE IF NOT EXISTS member_profiles(
    group_id TEXT REFERENCES groups(id), member_key TEXT, activity INTEGER, tags TEXT,
    PRIMARY KEY(group_id, member_key));
CREATE TABLE IF NOT EXISTS memory_topics(
    group_id TEXT REFERENCES groups(id), day INTEGER, topic TEXT, hits INTEGER,
    PRIMARY KEY(group_id, day, topic));
"""


def member_key(gid, sender_id):
    return sha256(json.dumps([gid, sender_id]).encode()).hexdigest()


def observe(conn, gid, sender_id, ts, text):
    if not sender_id:
        return
    key = member_key(gid, sender_id)
    row = conn.execute('SELECT tags FROM member_profiles WHERE group_id=? AND member_key=?',
                       (gid, key)).fetchone()
    tags = Counter(json.loads(row[0]) if row else {})
    for tag, pattern in (TOPICS | PREFERENCES).items():
        if re.search(pattern, text[:2000], re.I):
            tags[tag] += 1
            if tag in TOPICS:
                conn.execute("""INSERT INTO memory_topics VALUES (?,?,?,1)
                    ON CONFLICT(group_id,day,topic) DO UPDATE SET hits=hits+1""",
                             (gid, (ts+28800)//86400, tag))
    conn.execute("""INSERT INTO member_profiles VALUES (?,?,1,?)
        ON CONFLICT(group_id,member_key) DO UPDATE SET activity=activity+1,tags=excluded.tags""",
                 (gid, key, json.dumps(tags, ensure_ascii=False)))


def directory(root, gid):
    return root / 'memory' / sha256(gid.encode()).hexdigest()


def profile(activity, tags):
    counts = Counter(json.loads(tags))
    return dict(activity=activity,
                topics=[t for t, n in counts.most_common() if t in TOPICS][:3],
                preferences=[t for t, n in counts.most_common() if t in PREFERENCES and n >= 2][:2])


def refresh(conn, root, now_ts):
    day = (now_ts+28800)//86400
    for (gid,) in conn.execute('SELECT id FROM groups WHERE enabled=1'):
        folder = directory(root, gid)
        folder.mkdir(parents=True, exist_ok=True)
        rules = folder / 'RULES.md'
        if not rules.exists():
            rules.write_text('群定位：未设置。共识规则：以管理员公告为准。', encoding='utf8')
        with rules.open(encoding='utf-8-sig', errors='replace') as f:
            intro = f.read(500).strip()
        topics = conn.execute("""SELECT topic,sum(hits) AS n FROM memory_topics
            WHERE group_id=? AND day BETWEEN ? AND ? GROUP BY topic ORDER BY n DESC,topic LIMIT 5""",
                              (gid, day-6, day))
        summary = '、'.join(f'{t}（{n}）' for t, n in topics) or '暂无'
        lines = ['# 成员统计（群内匿名编号）']
        for key, count, tags in conn.execute(
                'SELECT member_key,activity,tags FROM member_profiles WHERE group_id=? ORDER BY member_key', (gid,)):
            data = profile(count, tags)
            lines.append(f"- {key[:12]} · {count} 条 · " + '、'.join(data['topics'] + data['preferences']))
        for name, body in [('MEMORY.md', f'# 群记忆\n{intro}\n近七天话题：{summary}\n'),
                           ('MEMBERS.md', '\n'.join(lines) + '\n')]:
            path = folder / name
            if not path.exists() or path.read_text('utf8', errors='replace') != body:
                tmp = path.with_suffix('.tmp')
                tmp.write_text(body, encoding='utf8')
                tmp.replace(path)


def context(conn, root, gid, sender_id):
    """Called with a query-only connection. Never create missing files here."""
    result = {}
    path = directory(root, gid) / 'MEMORY.md'
    try:
        with path.open(encoding='utf8') as f:
            result['index'] = f.read(800)
    except (OSError, UnicodeError):
        pass
    if sender_id:
        row = conn.execute('SELECT activity,tags FROM member_profiles WHERE group_id=? AND member_key=?',
                           (gid, member_key(gid, sender_id))).fetchone()
        if row:
            result['member'] = profile(*row)
    return result
