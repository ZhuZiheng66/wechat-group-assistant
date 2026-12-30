"""Local & custom Markdown knowledge base loader with priority weighting & group isolation.

Hot-reloads Markdown files from the configured knowledge directory (defaulting to
local ./knowledge/) plus any sibling obsidian_knowledge/ folder. Enforces root
containment (no symlink escape) and isolates per-group daily summaries so group A's
daily notes never leak into group B.
"""
from datetime import datetime, timedelta
from pathlib import Path
import hashlib
import re
import jieba
import core

MAX_DOC_BYTES = 512 * 1024
STOP = {
    '的', '了', '吗', '呢', '是', '在', '我', '你', '我们', '大家', '什么', '怎么',
    '一下', '请问', '求助', '这个', '那个', '怎么用', '可以', '有没有', '如何',
}


def _tokenize(text):
    text = text.casefold()
    terms = [t.strip() for t in jieba.cut_for_search(text) if len(t.strip()) >= 2
             and t not in STOP and re.search(r'\w', t)]
    terms.extend(re.findall(r'[a-z][a-z0-9]+', text))
    for alias, canonical in [('人工智能', 'ai'), ('提示词', 'prompt'), ('大语言模型', 'llm'),
                             ('检索增强生成', 'rag'), ('接口', 'api')]:
        if alias in text:
            terms.append(canonical)
        if re.search(r'(?<![a-z])' + canonical + r'(?![a-z])', text):
            terms.append(alias)
    return list(dict.fromkeys(terms))[:40]


def _safe_group_slug(group_id):
    gid = str(group_id or 'default')
    if re.fullmatch('[a-z0-9_-]{1,40}', gid):
        return gid
    return 'group-' + hashlib.sha256(gid.encode()).hexdigest()


def resolve_auto_dir():
    """Return local auto-distilled knowledge directory if it exists (defaults to private/knowledge_auto/)."""
    cfg_dir = str(core.config().get('kb_auto_dir') or '').strip()
    if cfg_dir:
        p = Path(cfg_dir)
        if '..' in p.parts:
            return None
        candidate = p.resolve() if p.is_absolute() else (core.ROOT / p).resolve()
    else:
        candidate = (core.DATA / 'knowledge_auto').resolve()
    return candidate if candidate.is_dir() else None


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
    if root_kind == 'auto_distill':
        return 1.35, '群聊自动沉淀知识'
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
    if name.lower() in ('readme.md', 'index.md', 'memory.md', 'members.md', 'rules.md'):
        return True
    if name.startswith('模板-') or 'Routine提示词' in name:
        return True
    return False


def _is_within_root(path: Path, root: Path):
    try:
        resolved = path.resolve()
        return resolved == path.absolute() and resolved.is_file() and resolved.is_relative_to(root.resolve()) and resolved.stat().st_size <= MAX_DOC_BYTES
    except (OSError, RuntimeError):
        return False


def _daily_allowed_for_group(rel: str, group_id):
    """Per-group daily summaries under 09-每日精华总结/<slug>/ are only visible to that group."""
    parts = rel.replace('\\', '/').split('/')
    if not parts or parts[0] not in ('09-每日精华总结', '11-群聊做梦记忆'):
        return True
    # Only files placed directly under 09-每日精华总结/ (shared manual reviews) or matching group_id subdir are visible.
    if len(parts) == 2:
        return parts[0] == '09-每日精华总结'
    if group_id is None:
        return False
    return parts[1] == _safe_group_slug(group_id)


def _auto_allowed_for_group(rel: str, group_id):
    """Auto-distilled files under <auto_dir>/<group_slug>/*.md are isolated per group."""
    parts = rel.replace('\\', '/').split('/')
    if len(parts) <= 1:
        return True
    if group_id is None:
        return False
    return parts[0] == _safe_group_slug(group_id)


def _iter_docs(group_id=None, include_all_daily=False):
    primary, extras = resolve_dirs()
    roots = [(primary, 'kb')] + [(d, 'obsidian') for d in extras]
    auto_dir = resolve_auto_dir()
    if auto_dir is not None:
        roots = [(d, 'auto_distill' if d == auto_dir else kind) for d, kind in roots]
    if auto_dir is not None and auto_dir != primary and auto_dir not in extras:
        roots.append((auto_dir, 'auto_distill'))
    docs = []
    for root, kind in roots:
        if not root.is_dir():
            continue
        for p in sorted(root.rglob('*.md')):
            if _should_skip(p) or not _is_within_root(p, root):
                continue
            rel = str(p.relative_to(root)).replace('\\', '/')
            if any(part.casefold() in ('03-私密', 'private', '.git') for part in p.relative_to(root).parts):
                continue
            if kind != 'auto_distill' and auto_dir and p.is_relative_to(auto_dir):
                continue  # nested auto root is visited separately with group checks
            if not include_all_daily:
                if kind == 'auto_distill':
                    if not _auto_allowed_for_group(rel, group_id):
                        continue
                elif not _daily_allowed_for_group(rel, group_id):
                    continue
            weight, category = _weight_for(rel, kind)
            docs.append((p, rel, weight, category))
    return primary, extras, docs


def _read_doc(path):
    try:
        mtime = path.stat().st_mtime
        with path.open('rb') as f:
            data = f.read(MAX_DOC_BYTES + 1)
        if len(data) > MAX_DOC_BYTES:
            return '', 0
        if data.startswith((b'\xff\xfe', b'\xfe\xff')):
            return data.decode('utf-16'), mtime
        if b'\x00' in data:
            return '', 0
        try:
            return data.decode('utf-8-sig'), mtime
        except UnicodeError:
            return data.decode('gb18030'), mtime
    except (OSError, UnicodeError):
        return '', 0


def _parse_rag_header(raw: str):
    """Parse optional 4-line lightweight RAG YAML frontmatter (module/tags/updated/summary)."""
    m = re.match(r'\A---\r?\n([\s\S]*?)\r?\n---\r?\n*', raw)
    if not m:
        return {}, raw
    meta = {}
    for line in m.group(1).splitlines():
        if ':' not in line:
            continue
        k, v = line.split(':', 1)
        k = k.strip().lower()
        if k in ('module', 'tags', 'updated', 'summary'):
            meta[k] = v.strip()
    return meta, raw[m.end():]


def _split_sections(path: Path, rel: str, weight: float, category: str):
    raw, mtime = _read_doc(path)
    meta, body_raw = _parse_rag_header(raw)
    meta_hint = ' '.join(v for k in ('module', 'tags', 'summary') if (v := meta.get(k)))
    parts = re.split(r'(?m)^(?=#{2,3}\s+)', body_raw)
    doc_title = meta.get('module') or path.stem
    m = re.search(r'(?m)^#\s+(.+)$', body_raw)
    if m:
        doc_title = m.group(1).strip()[:120]
    chunks = []
    for part in parts:
        body = part.strip()
        if len(body) < 3 or (body.startswith('#') and '\n' not in body):
            continue
        first_line = body.splitlines()[0].lstrip('#').strip()
        heading = first_line[:120] if body.startswith('#') else doc_title
        for offset in range(0, len(body), 1700):
            chunks.append({
                'source': f'{doc_title} / {heading}' if heading != doc_title else doc_title,
                'rel': rel,
                'category': category,
                'weight': weight,
                'meta': meta_hint,
                'text': body[offset:offset+1800],
                'mtime': mtime,
            })
    return chunks


def status():
    primary, extras, docs = _iter_docs(include_all_daily=True)
    cats = {}
    for _, _, _, cat in docs:
        cats[cat] = cats.get(cat, 0) + 1
    cfg_dir = str(core.config().get('kb_dir') or '').strip()
    auto_dir = resolve_auto_dir()
    extra_list = [str(x) for x in extras]
    if auto_dir is not None and str(auto_dir) not in extra_list and auto_dir != primary:
        extra_list.append(str(auto_dir))
    return {
        'active_dir': str(primary),
        'extra_dirs': extra_list,
        'auto_dir': str(auto_dir) if auto_dir is not None else str((core.DATA / 'knowledge_auto').resolve()),
        'auto_doc_count': cats.get('群聊自动沉淀知识', 0),
        'doc_count': len(docs),
        'categories': cats,
        'using_fallback': bool(cfg_dir) and primary != Path(cfg_dir).resolve(),
    }


def search(query, group_id=None, limit=5, max_chars=6500):
    """Retrieve top weighted Markdown sections relevant to query (group-isolated for daily summaries)."""
    q = str(query or '').strip()
    if not q or max_chars <= 0:
        return [], ''
    terms = list(dict.fromkeys(_tokenize(q)))
    if not terms:
        return [], ''
    _, _, docs = _iter_docs(group_id=group_id)
    scored = []
    q_lower = q.casefold()
    # Match API as a token, not inside 'rapid'. Keep Chinese substring recall.
    patterns = {t: re.compile(r'(?<![a-z0-9])' + re.escape(t) + r'(?![a-z0-9])')
                for t in terms if t.isascii()}
    entities = set(re.findall(r'[a-z][a-z0-9]{1,}', q_lower))
    for p, rel, weight, category in docs:
        for ch in _split_sections(p, rel, weight, category):
            hay_title = (ch['source'] + ' ' + ch['rel'] + ' ' + ch.get('meta', '')).lower()
            hay_body = ch['text'].lower()
            score = 0.0
            matched_terms = 0
            for t in terms:
                pattern = patterns.get(t)
                in_title = bool(pattern.search(hay_title)) if pattern else t in hay_title
                in_body = bool(pattern.search(hay_body)) if pattern else t in hay_body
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
            if entities and not any(patterns[t].search(hay_title + ' ' + hay_body)
                                    for t in entities if t in patterns):
                final_score *= 0.25
            scored.append((final_score, ch))
    scored.sort(key=lambda x: (-x[0], -x[1]['mtime']))
    picked, parts, used_chars = [], [], 0
    seen = set()
    for sc, ch in scored:
        fingerprint = re.sub(r'\s+', '', ch['text'].casefold())
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        if len(picked) >= limit:
            break
        block = f"【{ch['category']}｜{ch['source']}】\n{ch['text']}"
        remaining = max_chars - used_chars - (7 if picked else 0)
        if remaining <= 0:
            break
        block = block[:remaining]
        picked.append({
            'source': ch['source'],
            'category': ch['category'],
            'rel': ch['rel'],
            'score': round(sc, 2),
        })
        parts.append(block)
        used_chars += len(block) + (7 if len(parts) > 1 else 0)
    return picked, '\n\n---\n\n'.join(parts)


def recent_frontier(days=3, max_chars=3600):
    """Load recent X/Grok frontier Markdown notes from 10-前沿素材收件箱/."""
    primary, _ = resolve_dirs()
    inbox = primary / '10-前沿素材收件箱'
    if not inbox.is_dir():
        return ''
    cutoff = (datetime.now() - timedelta(days=days)).timestamp()
    files = []
    for p in inbox.glob('*.md'):
        if not _should_skip(p) and _is_within_root(p, primary):
            txt, mtime = _read_doc(p)
            if mtime >= cutoff:
                files.append((mtime, p, txt[:1600]))
    parts, total = [], 0
    for _, p, txt in sorted(files, reverse=True)[:4]:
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
