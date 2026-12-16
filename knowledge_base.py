"""Local & cloud Markdown knowledge base loader with priority weighting & group isolation.

Hot-reloads Markdown files from the configured knowledge directory (defaulting to
the cross-device Google Drive folder, falling back to local ./knowledge/) plus any
sibling obsidian_knowledge/ folder. Enforces root containment (no symlink escape)
and isolates per-group daily summaries so group A's daily notes never leak into group B.
"""
from datetime import datetime, timedelta
from pathlib import Path
import re
import jieba
import core

MAX_DOC_BYTES = 512 * 1024
STOP = {
    '的', '了', '吗', '呢', '是', '在', '我', '你', '我们', '大家', '什么', '怎么',
    '一下', '请问', '求助', '这个', '那个', '怎么用', '可以', '有没有', '如何',
}


def _tokenize(text):
    return [
        t.lower()
        for t in jieba.cut_for_search(text)
        if len(t.strip()) >= 1 and t.lower() not in STOP and re.search(r'[\w\u4e00-\u9fff]', t)
    ]


def _safe_group_slug(group_id):
    return re.sub(r'[^A-Za-z0-9_-]+', '_', str(group_id or 'default')).strip('_')[:40] or 'default'


def resolve_dirs():
    """Return active (primary_kb_dir, extra_dirs) with automatic local fallback."""
    cfg_dir = str(core.config().get('kb_dir') or '').strip()
    primary = Path(cfg_dir) if cfg_dir else (core.ROOT / 'knowledge')
    if not primary.is_dir():
        primary = core.ROOT / 'knowledge'
    primary = primary.resolve()
    extras = []
    sibling_obs = primary.parent / 'obsidian_knowledge'
    if sibling_obs.is_dir() and sibling_obs.resolve() != primary:
        extras.append(sibling_obs.resolve())
    return primary, extras


def _weight_for(rel_path, root_kind):
    rel = rel_path.replace('\\', '/')
    if root_kind == 'obsidian':
        return 1.25, '群主公开笔记'
    if '08-我的原创攻略' in rel:
        return 2.3, '群主原创攻略（最高优先级）'
    if '01-高频问题FAQ' in rel:
        return 1.7, '群高频FAQ'
    if '10-前沿素材收件箱' in rel:
        return 1.45, 'X/前沿最新素材'
    if '09-每日精华总结' in rel:
        return 1.0, '每日精华总结'
    return 1.5, '群专题攻略'


def _should_skip(path: Path):
    name = path.name
    if not name.lower().endswith('.md'):
        return True
    if name.lower() in ('readme.md', 'index.md'):
        return True
    if name.startswith('模板-') or 'Routine提示词' in name:
        return True
    return False


def _is_within_root(path: Path, root: Path):
    try:
        resolved = path.resolve()
        return resolved.is_file() and resolved.is_relative_to(root.resolve()) and resolved.stat().st_size <= MAX_DOC_BYTES
    except OSError:
        return False


def _daily_allowed_for_group(rel: str, group_id):
    """Per-group daily summaries under 09-每日精华总结/<slug>/ are only visible to that group."""
    parts = rel.replace('\\', '/').split('/')
    if not parts or parts[0] != '09-每日精华总结':
        return True
    # Only files placed directly under 09-每日精华总结/ (shared manual reviews) or matching group_id subdir are visible.
    if len(parts) == 2:
        return True
    if group_id is None:
        return False
    return parts[1] == _safe_group_slug(group_id)


def _iter_docs(group_id=None, include_all_daily=False):
    primary, extras = resolve_dirs()
    roots = [(primary, 'kb')] + [(d, 'obsidian') for d in extras]
    docs = []
    for root, kind in roots:
        if not root.is_dir():
            continue
        for p in sorted(root.rglob('*.md')):
            if _should_skip(p) or not _is_within_root(p, root):
                continue
            rel = str(p.relative_to(root)).replace('\\', '/')
            if not include_all_daily and not _daily_allowed_for_group(rel, group_id):
                continue
            weight, category = _weight_for(rel, kind)
            docs.append((p, rel, weight, category))
    return primary, extras, docs


def _split_sections(path: Path, rel: str, weight: float, category: str):
    try:
        raw = path.read_text('utf-8', errors='replace')
    except OSError:
        return []
    parts = re.split(r'(?m)^(?=#{2,3}\s+)', raw)
    doc_title = path.stem
    m = re.search(r'(?m)^#\s+(.+)$', raw)
    if m:
        doc_title = m.group(1).strip()
    chunks = []
    for part in parts:
        body = part.strip()
        if len(body) < 25:
            continue
        first_line = body.splitlines()[0].lstrip('#').strip()
        heading = first_line if body.startswith('#') else doc_title
        chunks.append({
            'source': f'{doc_title} / {heading}' if heading != doc_title else doc_title,
            'rel': rel,
            'category': category,
            'weight': weight,
            'text': body[:1800],
            'mtime': path.stat().st_mtime,
        })
    return chunks


def status():
    primary, extras, docs = _iter_docs(include_all_daily=True)
    cats = {}
    for _, _, _, cat in docs:
        cats[cat] = cats.get(cat, 0) + 1
    cfg_dir = str(core.config().get('kb_dir') or '').strip()
    return {
        'active_dir': str(primary),
        'extra_dirs': [str(x) for x in extras],
        'doc_count': len(docs),
        'categories': cats,
        'using_fallback': bool(cfg_dir) and primary != Path(cfg_dir).resolve(),
    }


def search(query, group_id=None, limit=5, max_chars=6500):
    """Retrieve top weighted Markdown sections relevant to query (group-isolated for daily summaries)."""
    q = str(query or '').strip()
    if not q:
        return [], ''
    terms = list(dict.fromkeys(_tokenize(q)))
    if not terms:
        return [], ''
    _, _, docs = _iter_docs(group_id=group_id)
    scored = []
    q_lower = q.lower()
    for p, rel, weight, category in docs:
        for ch in _split_sections(p, rel, weight, category):
            hay_title = (ch['source'] + ' ' + ch['rel']).lower()
            hay_body = ch['text'].lower()
            score = 0.0
            matched_terms = 0
            for t in terms:
                in_title = t in hay_title
                in_body = t in hay_body
                if in_title or in_body:
                    matched_terms += 1
                    t_boost = 1.6 if len(t) >= 3 else 1.0
                    score += (3.0 if in_title else 0.0) * t_boost + (1.2 if in_body else 0.0) * t_boost
            if matched_terms == 0:
                continue
            if len(q_lower) >= 4 and q_lower in hay_body:
                score += 4.0
            coverage = matched_terms / max(1, min(len(terms), 6))
            final_score = score * (1.0 + coverage) * ch['weight']
            scored.append((final_score, ch))
    scored.sort(key=lambda x: (-x[0], -x[1]['mtime']))
    picked, parts, used_chars = [], [], 0
    for sc, ch in scored:
        if len(picked) >= limit:
            break
        block = f"【{ch['category']}｜{ch['source']}】\n{ch['text']}"
        if used_chars + len(block) > max_chars and picked:
            continue
        picked.append({
            'source': ch['source'],
            'category': ch['category'],
            'rel': ch['rel'],
            'score': round(sc, 2),
        })
        parts.append(block)
        used_chars += len(block)
    return picked, '\n\n---\n\n'.join(parts)


def recent_frontier(days=3, max_chars=3600):
    """Load recent X/Grok frontier Markdown notes from 10-前沿素材收件箱/."""
    primary, _ = resolve_dirs()
    inbox = primary / '10-前沿素材收件箱'
    if not inbox.is_dir():
        return ''
    cutoff = (datetime.now() - timedelta(days=days)).timestamp()
    files = [
        p for p in inbox.glob('*.md')
        if not _should_skip(p) and _is_within_root(p, inbox) and p.stat().st_mtime >= cutoff
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    parts, total = [], 0
    for p in files[:4]:
        txt = p.read_text('utf-8', errors='replace').strip()
        if not txt:
            continue
        snippet = f"【前沿素材：{p.stem}】\n{txt[:1600]}"
        if total + len(snippet) > max_chars and parts:
            break
        parts.append(snippet)
        total += len(snippet)
    return '\n\n---\n\n'.join(parts)


def save_daily_summary(date_str, group_id, group_name, content):
    """Persist daily summary into per-group subdirectory under 09-每日精华总结/<group_slug>/."""
    primary, _ = resolve_dirs()
    slug = _safe_group_slug(group_id)
    out_dir = (primary / '09-每日精华总结' / slug).resolve()
    if not out_dir.is_relative_to(primary):
        raise ValueError('非法知识库导出路径')
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_group = re.sub(r'[\\/:*?"<>|\s]+', '_', str(group_name or '群聊')).strip('_')[:24]
    path = out_dir / f'{date_str}_{safe_group}_{slug[:8]}_每日精华.md'
    path.write_text(f'# {group_name} · {date_str} 每日精华总结\n\n{content.strip()}\n', encoding='utf-8')
    return path
