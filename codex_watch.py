"""Codex Reset & Service Status Watch (codex_reset_watch).

Data sources:
1. Default zero-setup source: OpenAI Status JSON (https://status.openai.com/api/v2/summary.json)
   plus optional configurable announcement/RSS/Atom URLs.
2. Optional local read-only probe hook command returning JSON quota status, detecting
   unscheduled quota jump resets (e.g. remaining_pct surges well before natural reset).

Safety & anti-spam:
- Persistent 24h event deduplication by normalized event_key in SQLite watch_events.
- Default mode is preview/notification-only (codex_watch_auto_send=False); automatic group
  delivery requires explicit user opt-in and still passes through Send Guard.
"""
from datetime import datetime
import hashlib
import json
import re
import shlex
import subprocess
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
import requests
import core

DEFAULT_STATUS_URL = 'https://status.openai.com/api/v2/summary.json'
DEDUP_WINDOW_SEC = 86400

CODEX_KEYWORDS = ('codex', 'codex cli', 'chatgpt codex')
SIGNAL_KEYWORDS = (
    'reset', 'quota', 'rate limit', 'rate-limit', 'limit lifted', 'limits lifted',
    'allowance', 'capacity', 'restored', 'resolved', 'recovered', 'recovery',
    'outage', 'degraded', 'mitigated', '重置', '限流', '额度', '恢复', '解除',
)
DEGRADED_STATUSES = {'degraded_performance', 'partial_outage', 'major_outage'}


def _is_allowed_url(url: str) -> bool:
    try:
        p = urlparse(str(url or '').strip())
    except Exception:
        return False
    if p.scheme == 'https' and p.hostname:
        return True
    if p.scheme == 'http' and p.hostname in ('127.0.0.1', 'localhost', '::1'):
        return True
    return False


def parse_url_list(value) -> list[str]:
    if isinstance(value, str):
        raw = [x.strip() for x in re.split(r'[\r\n,;]+', value) if x.strip()]
    elif isinstance(value, (list, tuple)):
        raw = [str(x).strip() for x in value if str(x).strip()]
    else:
        raw = []
    return list(dict.fromkeys(raw))


def _mentions_codex(text: str) -> bool:
    low = str(text or '').lower()
    return any(k in low for k in CODEX_KEYWORDS)


def _has_signal(text: str) -> bool:
    low = str(text or '').lower()
    return any(k in low for k in SIGNAL_KEYWORDS)


def _event_key(source: str, unique_part: str) -> str:
    raw = f'{source}|{str(unique_part or "").strip().lower()}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]


def _get_probe_state(probe_key: str) -> dict | None:
    with core.db() as c:
        row = c.execute('SELECT * FROM watch_probe_state WHERE probe_key=?', (probe_key,)).fetchone()
        return dict(row) if row else None


def _save_probe_state(probe_key: str, remaining_pct, reset_at: str, raw_obj: dict, ts: int):
    with core.db() as c:
        c.execute(
            '''INSERT INTO watch_probe_state(probe_key, remaining_pct, reset_at, raw_json, updated_ts)
               VALUES (?,?,?,?,?)
               ON CONFLICT(probe_key) DO UPDATE SET
                 remaining_pct=excluded.remaining_pct,
                 reset_at=excluded.reset_at,
                 raw_json=excluded.raw_json,
                 updated_ts=excluded.updated_ts''',
            (probe_key, remaining_pct, str(reset_at or ''), json.dumps(raw_obj, ensure_ascii=False)[:4000], int(ts)),
        )


def parse_openai_status(payload: dict, now_ts: int) -> list[dict]:
    """Detect Codex quota reset, limit lift, or major outage recovery from OpenAI Status summary JSON."""
    events: list[dict] = []
    if not isinstance(payload, dict):
        return events

    # 1. Check incidents mentioning Codex.
    for inc in payload.get('incidents') or []:
        if not isinstance(inc, dict):
            continue
        inc_id = str(inc.get('id') or '').strip()
        name = str(inc.get('name') or '').strip()
        status = str(inc.get('status') or '').lower()
        impact = str(inc.get('impact') or '').lower()
        updates = inc.get('incident_updates') or []
        latest_body = str(updates[0].get('body', '')) if updates and isinstance(updates[0], dict) else ''
        combined = f'{name}\n{latest_body}'
        if not _mentions_codex(combined):
            continue
        is_recovery = status in ('resolved', 'monitoring') and impact in ('minor', 'major', 'critical', 'none', '')
        is_signal = _has_signal(combined)
        if not (is_recovery or is_signal):
            continue
        evt_type = 'outage_recovery' if status in ('resolved', 'monitoring') else 'status_signal'
        if any(k in combined.lower() for k in ('reset', 'quota', 'rate limit', 'allowance', '重置', '限流', '额度')):
            evt_type = 'quota_reset_or_limit_lift'
        ukey = inc_id or hashlib.sha256(name.encode('utf-8')).hexdigest()[:16]
        updated_tag = str(inc.get('updated_at') or inc.get('resolved_at') or status)
        # Keep key stable per incident + terminal status so repeated polls within 24h dedup cleanly.
        ek = _event_key('openai_status_incident', f'{ukey}:{status}')
        summary = f'OpenAI 官方状态更新（{status or "update"}）：{name}'
        if latest_body:
            summary += '\n' + latest_body.strip()[:400]
        events.append({
            'event_key': ek,
            'source': 'openai_status',
            'event_type': evt_type,
            'title': name or 'OpenAI Codex 状态更新',
            'summary': summary,
            'url': str(inc.get('shortlink') or 'https://status.openai.com/'),
            'meta': {'incident_id': inc_id, 'status': status, 'updated_at': updated_tag},
        })

    # 2. Check Codex component transition from degraded/outage -> operational.
    for comp in payload.get('components') or []:
        if not isinstance(comp, dict):
            continue
        comp_name = str(comp.get('name') or '').strip()
        comp_id = str(comp.get('id') or comp_name).strip()
        comp_status = str(comp.get('status') or '').lower()
        if not _mentions_codex(comp_name):
            continue
        pkey = f'openai_comp:{comp_id}'
        prev = _get_probe_state(pkey)
        prev_status = ''
        if prev:
            try:
                prev_status = str(json.loads(prev.get('raw_json') or '{}').get('status', '')).lower()
            except Exception:
                prev_status = ''
        _save_probe_state(pkey, None, '', {'name': comp_name, 'status': comp_status}, now_ts)
        if prev_status in DEGRADED_STATUSES and comp_status == 'operational':
            day_bucket = datetime.fromtimestamp(now_ts, core.TZ).strftime('%Y-%m-%d')
            ek = _event_key('openai_status_component_recover', f'{comp_id}:{day_bucket}')
            events.append({
                'event_key': ek,
                'source': 'openai_status',
                'event_type': 'outage_recovery',
                'title': f'{comp_name} 已恢复正常',
                'summary': f'OpenAI 状态页显示组件「{comp_name}」已从 {prev_status} 恢复为 operational（正常运行）。',
                'url': 'https://status.openai.com/',
            })

    return events


def parse_feed_content(feed_url: str, raw_text: str) -> list[dict]:
    """Parse RSS 2.0, Atom, or simple JSON announcements for Codex reset/recovery signals."""
    events: list[dict] = []
    text = str(raw_text or '').strip()
    if not text:
        return events

    items: list[dict] = []
    if text.startswith('{') or text.startswith('['):
        try:
            data = json.loads(text)
            arr = data if isinstance(data, list) else (data.get('items') or data.get('entries') or data.get('events') or [])
            for x in arr:
                if isinstance(x, dict):
                    items.append({
                        'id': str(x.get('id') or x.get('url') or x.get('link') or x.get('title') or ''),
                        'title': str(x.get('title') or '').strip(),
                        'summary': str(x.get('summary') or x.get('content_text') or x.get('description') or '').strip(),
                        'url': str(x.get('url') or x.get('link') or feed_url).strip(),
                    })
        except json.JSONDecodeError:
            return events
    else:
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return events
        # Strip XML namespaces for resilient RSS/Atom parsing.
        def _local(tag: str) -> str:
            return tag.rsplit('}', 1)[-1].lower()

        for elem in root.iter():
            tag = _local(elem.tag)
            if tag not in ('item', 'entry'):
                continue
            title = ''
            desc = ''
            link = ''
            guid = ''
            for child in elem:
                ctag = _local(child.tag)
                if ctag == 'title' and not title:
                    title = (child.text or '').strip()
                elif ctag in ('description', 'summary', 'content') and not desc:
                    desc = re.sub(r'<[^>]+>', ' ', child.text or '').strip()
                elif ctag == 'link' and not link:
                    link = (child.attrib.get('href') or child.text or '').strip()
                elif ctag in ('guid', 'id') and not guid:
                    guid = (child.text or '').strip()
            items.append({
                'id': guid or link or title,
                'title': title,
                'summary': re.sub(r'\s+', ' ', desc)[:400],
                'url': link or feed_url,
            })

    for it in items:
        combined = f"{it['title']}\n{it['summary']}"
        if not (_mentions_codex(combined) and _has_signal(combined)):
            continue
        ek = _event_key('feed', it['id'] or f"{feed_url}|{it['title']}")
        events.append({
            'event_key': ek,
            'source': 'announcement_feed',
            'event_type': 'quota_reset_or_announcement',
            'title': it['title'] or 'Codex 公告更新',
            'summary': (f"{it['title']}\n{it['summary']}").strip()[:500],
            'url': it['url'] or feed_url,
        })
    return events


def evaluate_probe_payload(payload: dict, now_ts: int, jump_pct: float = 35.0) -> list[dict]:
    """Detect unscheduled quota jump resets from local read-only probe JSON output.

    Expected JSON fields:
      - remaining_pct (float 0..100, required)
      - reset_at (optional ISO-8601 string for the expected natural reset time)
      - natural_reset (optional bool; true suppresses alert)
      - unscheduled_reset (optional bool; true explicitly triggers alert)
      - note (optional string)
    """
    if not isinstance(payload, dict) or 'remaining_pct' not in payload:
        raise ValueError('本地探针输出 JSON 缺少 remaining_pct 字段')
    curr_pct = float(payload['remaining_pct'])
    if not (0.0 <= curr_pct <= 100.0):
        raise ValueError('本地探针 remaining_pct 应在 0–100 之间')
    curr_reset_at = str(payload.get('reset_at') or '').strip()
    note = str(payload.get('note') or '').strip()
    natural_flag = bool(payload.get('natural_reset', False))
    explicit_unscheduled = bool(payload.get('unscheduled_reset', False))

    pkey = 'local_codex_probe'
    prev = _get_probe_state(pkey)
    _save_probe_state(pkey, curr_pct, curr_reset_at, payload, now_ts)

    if natural_flag:
        return []

    events: list[dict] = []
    if explicit_unscheduled:
        bucket = f'{now_ts // 3600}:{round(curr_pct, 1)}'
        ek = _event_key('local_probe_explicit', bucket)
        events.append({
            'event_key': ek,
            'source': 'local_probe',
            'event_type': 'unscheduled_quota_reset',
            'title': '检测到 Codex 额度异常重置',
            'summary': f'本地探针检测到非自然周期的 Codex 额度重置，当前剩余配额：{curr_pct:.1f}%' + (f'（{note}）' if note else ''),
            'url': '',
        })
        return events

    if not prev or prev.get('remaining_pct') is None:
        return []

    prev_pct = float(prev['remaining_pct'])
    prev_reset_at = str(prev.get('reset_at') or '').strip()
    prev_ts = int(prev.get('updated_ts') or 0)
    prev_raw = {}
    try:
        prev_raw = json.loads(prev.get('raw_json') or '{}')
    except Exception:
        prev_raw = {}

    # Check if official reset credits increased (e.g. OpenAI granted bonus reset credits).
    try:
        curr_credits = max(0, int(payload.get('reset_credits_count') or 0))
    except (TypeError, ValueError):
        curr_credits = 0
    try:
        prev_credits = max(0, int(prev_raw.get('reset_credits_count') or 0))
    except (TypeError, ValueError):
        prev_credits = 0
    if curr_credits > prev_credits:
        day_bucket = datetime.fromtimestamp(now_ts, core.TZ).strftime('%Y-%m-%d')
        ek = _event_key('local_probe_credits', f'{day_bucket}:{prev_credits}->{curr_credits}')
        msg = f'本地探针检测到 Codex 新增额度重置券：可用数量从 {prev_credits} 增至 {curr_credits} 张'
        if note:
            msg += f'（{note}）'
        events.append({
            'event_key': ek,
            'source': 'local_probe',
            'event_type': 'unscheduled_quota_reset',
            'title': f'Codex 发放了新的额度重置券（可用 {curr_credits} 张）',
            'summary': msg,
            'url': '',
        })

    delta = curr_pct - prev_pct
    is_unscheduled = False
    detail = ''
    if prev_reset_at:
        try:
            expected_reset_ts = core.timestamp(prev_reset_at)
            expected_disp = datetime.fromtimestamp(expected_reset_ts, core.TZ).strftime('%Y-%m-%d %H:%M')
            # 1) Quota jumped >= jump_pct before natural reset
            # 2) Partially-used window (<=92%) snapped back near full (>=95%) >=30m early
            # 3) Window reset deadline itself moved forward >1h while >=30m before expected reset and quota didn't drop
            if delta >= float(jump_pct) and now_ts < expected_reset_ts - 300:
                is_unscheduled = True
                detail = f'原预计重置时间 {expected_disp}，提前恢复了 {delta:.1f}% 额度'
            elif (
                delta >= 8.0
                and prev_pct <= 92.0
                and curr_pct >= 95.0
                and now_ts < expected_reset_ts - 1800
            ):
                is_unscheduled = True
                detail = f'原预计重置时间 {expected_disp}，提前清零回满（+{delta:.1f}%）'
            elif curr_reset_at and now_ts < expected_reset_ts - 1800 and curr_pct >= prev_pct:
                try:
                    new_reset_ts = core.timestamp(curr_reset_at)
                    if new_reset_ts > expected_reset_ts + 3600:
                        new_disp = datetime.fromtimestamp(new_reset_ts, core.TZ).strftime('%Y-%m-%d %H:%M')
                        is_unscheduled = True
                        detail = f'原预计重置时间 {expected_disp}，周期已提前刷新至 {new_disp}'
                except Exception:
                    pass
        except Exception:
            pass
    elif delta >= float(jump_pct) and (now_ts - prev_ts) <= 3600 and prev_pct <= 65.0:
        is_unscheduled = True
        detail = f'短时间内剩余配额从 {prev_pct:.1f}% 突增至 {curr_pct:.1f}%（+{delta:.1f}%）'

    if is_unscheduled:
        day_bucket = datetime.fromtimestamp(now_ts, core.TZ).strftime('%Y-%m-%d')
        ek = _event_key('local_probe_jump', f'{day_bucket}:{int(prev_pct // 10)}->{int(curr_pct // 10)}')
        msg = f'检测到 Codex 非自然周期额度重置：剩余配额从 {prev_pct:.1f}% 升至 {curr_pct:.1f}%'
        if detail:
            msg += f'（{detail}）'
        if note:
            msg += f'。当前状态：{note}'
        msg += '。大家可以打开 Codex 看下自己的额度是否已刷新。'
        events.append({
            'event_key': ek,
            'source': 'local_probe',
            'event_type': 'unscheduled_quota_reset',
            'title': f'Codex 额度已提前重置（{prev_pct:.0f}% → {curr_pct:.0f}%）',
            'summary': msg,
            'url': '',
        })
    return events


def run_local_probe(command: str, timeout_sec: int = 20) -> dict:
    """Execute user-configured read-only probe command without shell=True and parse JSON stdout."""
    cmd_str = str(command or '').strip()
    if not cmd_str:
        return {}
    args = shlex.split(cmd_str, posix=False)
    # Strip surrounding quotes left by Windows shlex.split(posix=False)
    args = [a[1:-1] if len(a) >= 2 and a[0] == a[-1] and a[0] in ('"', "'") else a for a in args]
    if not args:
        raise ValueError('探针命令为空')
    proc = subprocess.run(
        args,
        cwd=str(core.ROOT),
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout_sec,
        shell=False,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    if proc.returncode != 0:
        raise ValueError(f'本地探针退出码 {proc.returncode}')
    try:
        return json.loads((proc.stdout or '').strip())
    except json.JSONDecodeError:
        raise ValueError('本地探针输出不是合法 JSON') from None


def format_group_notice(evt: dict) -> str:
    """Format a concise plain-text WeChat group reminder for Codex reset/recovery."""
    if evt.get('source') == 'local_probe':
        # Account percentages, timestamps and custom notes stay on this device.
        return '【Codex 动态提醒】本地观察到额度变化，可能只影响部分账号。请在自己的账号中核实。'
    lines = [f"【Codex 动态提醒】{evt['title']}"]
    summary = str(evt.get('summary') or '').strip()
    if summary and summary != evt['title']:
        lines.append(summary[:420])
    url = str(evt.get('url') or '').strip()
    if url:
        lines.append(f'详情：{url}')
    text = core.wechat_plain_text('\n'.join(lines))
    return text[:900]


def _target_groups(cfg: dict) -> list[dict]:
    selected = parse_url_list(cfg.get('codex_watch_group_ids', []))
    with core.db() as c:
        if selected:
            placeholders = ','.join('?' for _ in selected)
            rows = c.execute(
                f'SELECT * FROM groups WHERE enabled=1 AND reply_enabled=1 AND id IN ({placeholders})',
                selected,
            ).fetchall()
        else:
            rows = c.execute('SELECT * FROM groups WHERE enabled=1 AND reply_enabled=1').fetchall()
    return [dict(r) for r in rows]


def _persist_and_dispatch(candidates: list[dict], now_ts: int, auto_send: bool, cfg: dict) -> list[dict]:
    created_events: list[dict] = []
    now_iso = datetime.fromtimestamp(now_ts, core.TZ).isoformat()
    groups = _target_groups(cfg) if auto_send else []

    for evt in candidates:
        ek = evt['event_key']
        eid = hashlib.sha256(f'{ek}:{now_ts}'.encode('utf-8')).hexdigest()[:24]
        status = 'queued' if (auto_send and groups) else 'preview'
        with core.db() as c:
            c.execute('BEGIN IMMEDIATE')
            if c.execute('SELECT 1 FROM watch_events WHERE event_key=? AND created_ts>=? LIMIT 1',
                         (ek, now_ts - DEDUP_WINDOW_SEC)).fetchone():
                continue
            c.execute(
                '''INSERT INTO watch_events(
                     id, event_key, source, title, summary, event_type, url, status, created_ts, created
                   ) VALUES (?,?,?,?,?,?,?,?,?,?)''',
                (
                    eid, ek, evt['source'], evt['title'][:200], evt['summary'][:1200],
                    evt['event_type'], str(evt.get('url') or '')[:400], status, int(now_ts), now_iso,
                ),
            )
            if auto_send and groups:
                notice = format_group_notice(evt)
                for g in groups:
                    ref = f'codex_watch:{g["id"]}:{eid}'
                    c.execute(
                        'INSERT OR IGNORE INTO outbox(group_id,content,kind,ref,created) VALUES (?,?,?,?,?)',
                        (g['id'], notice, 'codex_watch', ref, now_iso),
                    )
        core.event(
            f'Codex 监测命中：{evt["title"]}'
            + ('（已进入发群队列）' if (auto_send and groups) else '（仅本地通知与预览，未自动发群）')
        )
        created_events.append({**evt, 'id': eid, 'status': status, 'created': now_iso})
    return created_events


def queue_event_manually(event_id: str, group_ids: list[str] | None = None) -> int:
    """Allow user to manually queue a previewed Codex watch event to enabled groups."""
    cfg = core.config()
    with core.db() as c:
        row = c.execute('SELECT * FROM watch_events WHERE id=?', (str(event_id).strip(),)).fetchone()
        if not row:
            raise ValueError('监测事件不存在')
        evt = dict(row)
    target_cfg = dict(cfg)
    if group_ids:
        target_cfg['codex_watch_group_ids'] = group_ids
    groups = _target_groups(target_cfg)
    if not groups:
        raise ValueError('没有已启用且开启响应的目标群，无法入队发送')
    notice = format_group_notice(evt)
    now_iso = core.now().isoformat()
    queued = 0
    with core.db() as c:
        for g in groups:
            ref = f'codex_watch_manual:{g["id"]}:{evt["id"]}'
            cur = c.execute(
                'INSERT OR IGNORE INTO outbox(group_id,content,kind,ref,created) VALUES (?,?,?,?,?)',
                (g['id'], notice, 'codex_watch', ref, now_iso),
            )
            queued += cur.rowcount
        c.execute("UPDATE watch_events SET status='queued' WHERE id=?", (evt['id'],))
    core.event(f'Codex 监测事件已人工确认入队（{queued} 个群）')
    return queued


def check_once(now_ts: int | None = None, http_get=None, probe_runner=None) -> dict:
    """Execute one poll cycle across OpenAI Status, optional feeds, and optional local probe.

    Raises RuntimeError if every configured data source fails (allowing scheduler circuit breaker to trip).
    """
    cfg = core.config()
    ts = int(now_ts if now_ts is not None else core.now().timestamp())
    def get_source(url, timeout):
        return requests.get(url, timeout=timeout, allow_redirects=False)

    getter = http_get or get_source
    runner = probe_runner or run_local_probe

    candidates: list[dict] = []
    errors: list[str] = []
    attempted = 0

    # Source 1a: OpenAI Status JSON
    status_url = str(cfg.get('codex_watch_status_url') or DEFAULT_STATUS_URL).strip()
    if status_url:
        attempted += 1
        if not _is_allowed_url(status_url):
            errors.append('OpenAI Status 地址必须使用 HTTPS')
        else:
            try:
                r = getter(status_url, timeout=(5, 15))
                if not getattr(r, 'ok', False) or getattr(r, 'is_redirect', False):
                    raise ValueError(f'HTTP {getattr(r, "status_code", "error")}')
                candidates.extend(parse_openai_status(r.json(), ts))
            except Exception as exc:
                errors.append(f'status_url 失败：{exc}')

    # Source 1b: Optional announcement / RSS URLs
    for feed_url in parse_url_list(cfg.get('codex_watch_feed_urls', [])):
        from supervisor import SUPERVISOR
        SUPERVISOR.progress()
        attempted += 1
        if not _is_allowed_url(feed_url):
            errors.append(f'公告地址协议无效：{feed_url}')
            continue
        try:
            r = getter(feed_url, timeout=(5, 15))
            if not getattr(r, 'ok', False) or getattr(r, 'is_redirect', False):
                raise ValueError(f'HTTP {getattr(r, "status_code", "error")}')
            candidates.extend(parse_feed_content(feed_url, getattr(r, 'text', '')))
        except Exception as exc:
            errors.append(f'feed 失败（{feed_url}）：{exc}')

    # Source 2: Optional local read-only probe command
    probe_cmd = str(cfg.get('codex_watch_probe_cmd') or '').strip()
    if probe_cmd:
        attempted += 1
        try:
            payload = runner(probe_cmd)
            jump_pct = float(cfg.get('codex_watch_probe_jump_pct', 35) or 35)
            candidates.extend(evaluate_probe_payload(payload, ts, jump_pct=jump_pct))
        except Exception as exc:
            errors.append(f'本地探针失败：{exc}')

    if attempted > 0 and len(errors) >= attempted:
        raise RuntimeError('；'.join(errors))

    auto_send = bool(cfg.get('codex_watch_auto_send', False))
    created = _persist_and_dispatch(candidates, ts, auto_send=auto_send, cfg=cfg)
    return {
        'checked_at': datetime.fromtimestamp(ts, core.TZ).isoformat(),
        'detected': len(candidates),
        'created': len(created),
        'events': created,
        'errors': errors,
    }


def recent_events(limit: int = 20) -> list[dict]:
    with core.db() as c:
        return [
            dict(r)
            for r in c.execute(
                'SELECT * FROM watch_events ORDER BY created_ts DESC, rowid DESC LIMIT ?',
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        ]
