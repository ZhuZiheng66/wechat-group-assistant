"""Outgoing Send Guard: rate limits, short-window similarity dedup, audit ledger, and strict sender_id auth.

All outgoing group deliveries must pass through check_send_allowed() before touching
any transport. Decisions and final delivery states are persisted in SQLite send_records.
"""
from difflib import SequenceMatcher
import hashlib
import re
import unicodedata
import core

SOURCE_BY_KIND = {
    'answer': 'mention_answer',
    'daily': 'daily_digest',
    'warmup_auto': 'warmup_auto',
    'warmup_manual': 'warmup_manual',
    'codex_watch': 'codex_reset_watch',
    'ai_radar': 'ai_radar_brief',
}


def normalize_text(text: str) -> str:
    """Normalize text for exact/near-duplicate detection without altering original payload."""
    t = unicodedata.normalize('NFKC', str(text or '')).lower().strip()
    t = re.sub(r'\s+', ' ', t)
    t = re.sub(r'[^\w\u4e00-\u9fff ]+', '', t)
    return t.strip()


def normalized_hash(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode('utf-8')).hexdigest()[:32]


def similarity_ratio(norm_a: str, norm_b: str) -> float:
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0
    # Quick length-ratio bound before running SequenceMatcher.
    la, lb = len(norm_a), len(norm_b)
    if min(la, lb) / max(la, lb) < 0.5:
        return 0.0
    return SequenceMatcher(None, norm_a, norm_b).ratio()


def parse_sender_id_list(value) -> list[str]:
    """Parse configured admin sender_ids into a clean deduplicated list."""
    if isinstance(value, str):
        raw = re.split(r'[\s,;]+', value.strip())
    elif isinstance(value, (list, tuple, set)):
        raw = [str(x).strip() for x in value]
    else:
        raw = []
    return list(dict.fromkeys(x for x in raw if x))


def is_admin_sender(sender_id: str, admin_ids=None) -> bool:
    """Strictly verify group owner/admin privilege by immutable sender_id only (never nickname)."""
    sid = str(sender_id or '').strip()
    if not sid:
        return False
    allowed = parse_sender_id_list(
        core.config().get('admin_sender_ids', []) if admin_ids is None else admin_ids
    )
    return sid in allowed


def record_send(
    group_id: str,
    content: str,
    status: str,
    kind: str = '',
    source: str = '',
    ref: str = '',
    outbox_id=None,
    reason: str = '',
    now_ts: int | None = None,
    conn=None,
) -> int:
    """Append an immutable audit record to SQLite send_records."""
    ts = int(now_ts if now_ts is not None else core.now().timestamp())
    created = core.datetime.fromtimestamp(ts, core.TZ).isoformat()
    norm = normalize_text(content)
    chash = hashlib.sha256(norm.encode('utf-8')).hexdigest()[:32]
    src = (source or SOURCE_BY_KIND.get(kind, '') or kind or 'unknown').strip()
    preview = str(content or '').strip().replace('\r\n', '\n')[:200]
    params = (
        str(group_id),
        outbox_id,
        str(kind or ''),
        src,
        str(ref or ''),
        chash,
        norm[:1000],
        preview,
        str(status),
        str(reason or '')[:300],
        ts,
        created,
    )
    sql = '''INSERT INTO send_records(
                 group_id, outbox_id, kind, source, ref,
                 content_hash, content_norm, content_preview,
                 status, reason, ts, created
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)'''
    if conn is not None:
        return int(conn.execute(sql, params).lastrowid)
    with core.db() as c:
        return int(c.execute(sql, params).lastrowid)


def check_send_allowed(
    group_id: str,
    content: str,
    kind: str = 'answer',
    source: str = '',
    ref: str = '',
    outbox_id=None,
    now_ts: int | None = None,
    record_block: bool = True,
    conn=None,
) -> tuple[bool, str, str]:
    """Code-level outgoing gate: global/per-group hourly sliding-window limits + short-window dedup.

    Returns (allowed: bool, code: str, reason: str).
    """
    cfg = core.config()
    ts = int(now_ts if now_ts is not None else core.now().timestamp())
    hour_ago = ts - 3600
    global_limit = int(cfg.get('send_global_hourly_limit', 30) or 0)
    group_limit = int(cfg.get('send_group_hourly_limit', 12) or 0)
    dedup_window = int(cfg.get('send_dedup_window_sec', 300) or 0)
    sim_threshold = float(cfg.get('send_dedup_similarity', 0.88) or 0.88)

    norm = normalize_text(content)
    chash = hashlib.sha256(norm.encode('utf-8')).hexdigest()[:32]
    src = (source or SOURCE_BY_KIND.get(kind, '') or kind or 'unknown').strip()

    def _run(c):
        def _maybe_log_block(code: str, reason: str):
            if not record_block:
                return
            if outbox_id is not None and code == 'blocked_rate':
                recent_same = c.execute(
                    "SELECT 1 FROM send_records WHERE outbox_id=? AND status='blocked_rate' AND ts>=? LIMIT 1",
                    (outbox_id, ts - 60),
                ).fetchone()
                if recent_same:
                    return
            record_send(
                group_id=group_id,
                content=content,
                status=code,
                kind=kind,
                source=src,
                ref=ref,
                outbox_id=outbox_id,
                reason=reason,
                now_ts=ts,
                conn=c,
            )

        if global_limit > 0:
            global_used = c.execute(
                "SELECT count(*) FROM send_records WHERE status IN ('sent','uncertain') AND ts>?",
                (hour_ago,),
            ).fetchone()[0]
            if global_used >= global_limit:
                reason = f'触发全局每小时限流（近1小时已发 {global_used}/{global_limit} 条）'
                _maybe_log_block('blocked_rate', reason)
                return False, 'blocked_rate', reason

        if group_limit > 0:
            group_used = c.execute(
                "SELECT count(*) FROM send_records WHERE group_id=? AND status IN ('sent','uncertain') AND ts>?",
                (str(group_id), hour_ago),
            ).fetchone()[0]
            if group_used >= group_limit:
                reason = f'触发单群每小时限流（本群近1小时已发 {group_used}/{group_limit} 条）'
                _maybe_log_block('blocked_rate', reason)
                return False, 'blocked_rate', reason

        if dedup_window > 0 and norm:
            cutoff = ts - dedup_window
            recent_rows = c.execute(
                '''SELECT content_hash, content_norm, ts FROM send_records
                   WHERE group_id=? AND status IN ('sent','uncertain') AND ts>=?
                   ORDER BY ts DESC LIMIT 30''',
                (str(group_id), cutoff),
            ).fetchall()
            for row in recent_rows:
                if row['content_hash'] == chash:
                    reason = f'短时间（{dedup_window}s 内）同群已发送完全相同内容，已拦截防刷屏'
                    _maybe_log_block('blocked_dup', reason)
                    return False, 'blocked_dup', reason
                prev_norm = str(row['content_norm'] or '')
                if len(norm) >= 6 and len(prev_norm) >= 6:
                    ratio = similarity_ratio(norm, prev_norm)
                    if ratio >= sim_threshold:
                        reason = f'短时间（{dedup_window}s 内）同群已发送高度相似内容（相似度 {ratio:.2f}），已拦截防刷屏'
                        _maybe_log_block('blocked_dup', reason)
                        return False, 'blocked_dup', reason

        return True, 'allowed', ''

    if conn is not None:
        return _run(conn)
    with core.db() as c:
        return _run(c)


def summary(limit: int = 20, now_ts: int | None = None) -> dict:
    """Return current hourly usage counters and recent send ledger entries for Web UI."""
    cfg = core.config()
    ts = int(now_ts if now_ts is not None else core.now().timestamp())
    hour_ago = ts - 3600
    with core.db() as c:
        global_used = c.execute(
            "SELECT count(*) FROM send_records WHERE status IN ('sent','uncertain') AND ts>?",
            (hour_ago,),
        ).fetchone()[0]
        blocked_hour = c.execute(
            "SELECT count(*) FROM send_records WHERE status IN ('blocked_rate','blocked_dup') AND ts>?",
            (hour_ago,),
        ).fetchone()[0]
        per_group = {
            r['group_id']: r['cnt']
            for r in c.execute(
                "SELECT group_id, count(*) AS cnt FROM send_records WHERE status IN ('sent','uncertain') AND ts>? GROUP BY group_id",
                (hour_ago,),
            ).fetchall()
        }
        records = [
            dict(r)
            for r in c.execute(
                '''SELECT s.id, s.group_id, COALESCE(g.name, s.group_id) AS group_name,
                          s.kind, s.source, s.status, s.reason, s.content_preview, s.created
                   FROM send_records s
                   LEFT JOIN groups g ON g.id=s.group_id
                   ORDER BY s.id DESC LIMIT ?''',
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        ]
    return {
        'global_hourly_used': int(global_used),
        'global_hourly_limit': int(cfg.get('send_global_hourly_limit', 30) or 0),
        'group_hourly_limit': int(cfg.get('send_group_hourly_limit', 12) or 0),
        'dedup_window_sec': int(cfg.get('send_dedup_window_sec', 300) or 0),
        'blocked_last_hour': int(blocked_hour),
        'per_group_hourly_used': per_group,
        'records': records,
    }
