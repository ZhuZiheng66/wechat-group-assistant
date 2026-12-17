r"""微信主号纯只读「每日收件箱」扫描脚本（物理隔离：不含任何发送/点击/Hook代码）。

用途：
  仅以只读临时快照方式读取本机微信数据库，扫出最近 N 小时内所有有新消息的
  【真人私聊】和【活跃群聊】，输出结构化草稿到本机 private/daily_inbox/（绝不自动上传），
  供用户本人或本地 AI 进一步筛出“必须回复 / 值得关注 / 可以忽略”的每日微信收件箱简报。

示例：
  .\.venv\Scripts\python.exe scripts/daily_inbox_digest.py --hours 36
  .\.venv\Scripts\python.exe scripts/daily_inbox_digest.py --hours 24 --use-default-account
"""
import argparse
import datetime
import hashlib
import json
import logging
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'vendor/WeChatDataAnalysis/src'))

import core
import local_source
from scripts.main_account_readonly_mine import load_main_source, open_readonly_snapshot

logging.disable(logging.CRITICAL)

IGNORE_EXACT = {
    'weixin', 'newsapp', 'filehelper', 'qmessage', 'fmessage', 'floatbottle',
    'medianote', 'brandsessionholder', 'notifymessage', 'mphelper', 'qqmail',
    'tmessage', 'qqsync', 'weibo', 'shakeapp', 'lbsapp', 'voiceinputapp',
    'voipapp', 'officialaccounts', 'service_officialaccounts', 'BrandEcs',
}
IGNORE_PREFIXES = ('gh_', 'fake_', 'weixin_', 'appbrand', 'wxgame')


def is_ignored_chat(username: str) -> bool:
    if not username:
        return True
    if username in IGNORE_EXACT:
        return True
    low = username.lower()
    return any(low.startswith(p) for p in IGNORE_PREFIXES)


def load_contacts(key, store: Path):
    td, c = open_readonly_snapshot(key, store / 'contact/contact.db')
    try:
        rows = c.execute('SELECT username, nick_name, remark FROM contact').fetchall()
        table_map = {}
        name_map = {}
        for r in rows:
            u = r['username'] or ''
            display = (r['remark'] or r['nick_name'] or u).strip()
            name_map[u] = display
            if is_ignored_chat(u):
                continue
            tbl = 'Msg_' + hashlib.md5(u.encode()).hexdigest()
            table_map[tbl] = {
                'username': u,
                'name': display,
                'nick_name': (r['nick_name'] or '').strip(),
                'remark': (r['remark'] or '').strip(),
                'is_group': u.endswith('@chatroom'),
            }
        return table_map, name_map
    finally:
        c.close()
        td.cleanup()


def parse_message_row(row_dict, names_by_id, name_map, own_id, is_group):
    kind = int(row_dict['local_type']) & 0xFFFFFFFF
    # Skip sticker / recall noise if empty, keep text/image/voice/video/appmsg
    if kind not in (1, 3, 34, 43, 49):
        return None
    raw_body = local_source.decode(row_dict.get('compress_content') or row_dict.get('message_content'))
    sender_id = names_by_id.get(row_dict.get('real_sender_id'), '')
    body = raw_body

    if is_group and ':\n' in body:
        prefix, rem = body.split(':\n', 1)
        if prefix == sender_id or prefix.startswith('wxid_') or len(prefix) <= 32 and ' ' not in prefix:
            sender_id = prefix
            body = rem

    # On 1v1 chats, real_sender_id often resolves directly to own or peer
    is_self = (sender_id == own_id) or (row_dict.get('is_sender') == 1)
    sender_name = '我' if is_self else name_map.get(sender_id, sender_id or '对方')

    text = ''
    if kind == 1:
        text = body.strip()
    elif kind == 3:
        text = '[图片]'
    elif kind == 34:
        text = '[语音]'
    elif kind == 43:
        text = '[视频]'
    elif kind == 49:
        try:
            xml = ET.fromstring(body)
            app_type = xml.findtext('.//appmsg/type', '')
            title = (xml.findtext('.//appmsg/title', '') or '').strip()
            des = (xml.findtext('.//appmsg/des', '') or '').strip()
            url = (xml.findtext('.//appmsg/url', '') or '').strip()
            quote = (xml.findtext('.//refermsg/content', '') or '').strip()
            if quote.lstrip().startswith('<'):
                quote = '[引用富文本]'
            parts = []
            if title:
                parts.append(title)
            if des and des != title and len(des) <= 100:
                parts.append(des)
            if url:
                parts.append(url)
            if quote:
                parts.append(f'引用:{quote[:80]}')
            text = ' | '.join(parts) if parts else f'[卡片/文件 type={app_type}]'
        except ET.ParseError:
            text = '[富文本/文件]'

    text = re.sub(r'\s+', ' ', text).strip()
    if not text or 'support.weixin.qq.com/cgi-bin/mmsupport-bin' in text:
        return None

    source = local_source.decode(row_dict.get('source'))
    mentioned_me = bool(own_id and source and own_id in source)

    return {
        'ts': int(row_dict['create_time']),
        'sender': sender_name,
        'sender_id': sender_id,
        'is_self': is_self,
        'kind': kind,
        'mentioned_me': mentioned_me,
        'text': text[:400],
    }


def scan_inbox(key, store: Path, own_id: str, since_ts: int):
    table_map, name_map = load_contacts(key, store)
    chats = {}

    for db_path in sorted((store / 'message').glob('message_*.db')):
        if not db_path.stem.removeprefix('message_').isdigit():
            continue
        td, c = open_readonly_snapshot(key, db_path)
        try:
            existing = {
                r['name']
                for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'")
            }
            target_tables = existing & set(table_map.keys())
            if not target_tables:
                continue
            names_by_id = {
                r['rowid']: r['user_name']
                for r in c.execute('SELECT rowid, user_name FROM Name2Id')
            }
            for tbl in target_tables:
                cols = {r['name'] for r in c.execute(f'PRAGMA table_info("{tbl}")')}
                has_is_sender = 'is_sender' in cols
                sel_cols = 'create_time, local_type, real_sender_id, compress_content, message_content, source' + (', is_sender' if has_is_sender else '')
                rows = c.execute(
                    f'SELECT {sel_cols} FROM "{tbl}" WHERE create_time >= ? ORDER BY create_time',
                    (since_ts,),
                ).fetchall()
                if not rows:
                    continue
                meta = table_map[tbl]
                entry = chats.setdefault(meta['username'], {
                    'username': meta['username'],
                    'name': meta['name'],
                    'is_group': meta['is_group'],
                    'messages': [],
                })
                for r in rows:
                    item = parse_message_row(dict(r), names_by_id, name_map, own_id, meta['is_group'])
                    if item:
                        entry['messages'].append(item)
        finally:
            c.close()
            td.cleanup()

    dms = []
    groups = []
    for entry in chats.values():
        msgs = sorted(entry['messages'], key=lambda x: x['ts'])
        if not msgs:
            continue
        entry['messages'] = msgs
        entry['count'] = len(msgs)
        entry['last_ts'] = msgs[-1]['ts']
        entry['last_is_self'] = msgs[-1]['is_self']
        entry['mentioned_me_count'] = sum(1 for m in msgs if m['mentioned_me'])
        entry['incoming_count'] = sum(1 for m in msgs if not m['is_self'])
        if entry['is_group']:
            groups.append(entry)
        else:
            dms.append(entry)

    dms.sort(key=lambda x: (not x['last_is_self'], x['last_ts']), reverse=True)
    groups.sort(key=lambda x: (x['mentioned_me_count'] > 0, x['count'], x['last_ts']), reverse=True)
    return dms, groups


def format_time(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, core.TZ).strftime('%m-%d %H:%M')


def find_latest_ts(key, store: Path) -> int:
    max_ts = 0
    for db_path in sorted((store / 'message').glob('message_*.db')):
        if not db_path.stem.removeprefix('message_').isdigit():
            continue
        td, c = open_readonly_snapshot(key, db_path)
        try:
            for (tname,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"):
                r = c.execute(f'SELECT max(create_time) FROM "{tname}"').fetchone()
                if r and r[0] and int(r[0]) > max_ts:
                    max_ts = int(r[0])
        finally:
            c.close()
            td.cleanup()
    return max_ts


def main():
    parser = argparse.ArgumentParser(description='微信主号纯只读每日收件箱扫描工具（无任何发送/Hook功能）')
    parser.add_argument('--hours', type=int, default=24, help='扫描过去 N 小时消息（默认 24）')
    parser.add_argument('--use-default-account', action='store_true', help='使用默认 wechat-key.dpapi 而非主号专用凭据')
    parser.add_argument('--anchor-latest', action='store_true', help='若本机主号未实时在线，自动以库内最新消息时间为锚点往前扫 N 小时')
    parser.add_argument('--tag', default='', help='输出文件后缀标签（如 main / bot）')
    args = parser.parse_args()

    key, store, account = load_main_source(use_default=args.use_default_account)
    own_id = account.rsplit('_', 1)[0]
    now_dt = core.now()
    latest_ts = find_latest_ts(key, store)
    anchor_ts = latest_ts if (args.anchor_latest and latest_ts > 0) else int(now_dt.timestamp())
    since_ts = anchor_ts - args.hours * 3600

    dms, groups = scan_inbox(key, store, own_id, since_ts)

    out_dir = core.DATA / 'daily_inbox'
    out_dir.mkdir(parents=True, exist_ok=True)
    day_str = now_dt.strftime('%Y-%m-%d')
    suffix = f'_{args.tag}' if args.tag else ''

    payload = {
        'generated_at': now_dt.isoformat(),
        'hours': args.hours,
        'latest_synced_at': datetime.datetime.fromtimestamp(latest_ts, core.TZ).isoformat() if latest_ts else None,
        'anchor': datetime.datetime.fromtimestamp(anchor_ts, core.TZ).isoformat(),
        'since': datetime.datetime.fromtimestamp(since_ts, core.TZ).isoformat(),
        'dm_count': len(dms),
        'group_count': len(groups),
        'dms': dms,
        'groups': groups,
    }
    json_path = out_dir / f'{day_str}{suffix}_raw.json'
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')

    anchor_str = datetime.datetime.fromtimestamp(anchor_ts, core.TZ).strftime('%Y-%m-%d %H:%M')
    since_str = datetime.datetime.fromtimestamp(since_ts, core.TZ).strftime('%Y-%m-%d %H:%M')
    lines = [
        f'# 微信纯只读扫描原始摘要（窗口 {since_str} ～ {anchor_str}｜生成于 {now_dt.strftime("%Y-%m-%d %H:%M")}）',
        f'活跃私聊：{len(dms)} 个｜活跃群聊：{len(groups)} 个',
        '',
        '## 一、活跃私聊（待回复优先）',
    ]
    for dm in dms:
        flag = '【可能待回】' if not dm['last_is_self'] else '【我已回】'
        lines.append(f"\n### {flag} {dm['name']}（{dm['count']} 条，最近 {format_time(dm['last_ts'])}）")
        for m in dm['messages'][-15:]:
            lines.append(f"- [{format_time(m['ts'])}] {m['sender']}: {m['text']}")

    lines.append('\n## 二、活跃群聊（@我 / 活跃度排序）')
    for g in groups:
        at_tag = f"【@我 {g['mentioned_me_count']} 次】" if g['mentioned_me_count'] else ''
        lines.append(f"\n### {at_tag}{g['name']}（{g['count']} 条，最近 {format_time(g['last_ts'])}）")
        picked = []
        for m in g['messages']:
            if m['mentioned_me'] or len(m['text']) >= 12 or m['kind'] == 49:
                picked.append(m)
        if not picked:
            picked = g['messages'][-10:]
        for m in picked[-40:]:
            prefix = '[@我] ' if m['mentioned_me'] else ''
            lines.append(f"- [{format_time(m['ts'])}] {prefix}{m['sender']}: {m['text']}")

    txt_path = out_dir / f'{day_str}{suffix}_digest_input.txt'
    txt_path.write_text('\n'.join(lines), encoding='utf-8')

    print(f'扫描完成：窗口 {since_str} ～ {anchor_str}，共发现 {len(dms)} 个活跃私聊、{len(groups)} 个活跃群聊。')
    print(f'已输出本机临时草稿：{txt_path}（共 {len(lines)} 行）')


if __name__ == '__main__':
    main()
