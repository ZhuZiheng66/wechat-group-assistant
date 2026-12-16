r"""主号纯只读采矿脚本（物理隔离：不含任何发送/点击/Hook代码）。

用途：
  仅以只读快照方式读取主号指定的高质量外部 AI 群（如 AI交流群、Claude小分队等），
  提取最近 N 天的新鲜讨论/链接，输出到本机 private/main_mine/（绝不上传原文）；
  可选加 --summarize 先在本地强正则脱敏，再调已配置模型提炼成【纯干货 Markdown】，
  自动投递到云盘「群知识库/10-前沿素材收件箱/」，供暗影精灵小号答疑与暖群使用。

示例：
  .\.venv\Scripts\python.exe scripts/main_account_readonly_mine.py --days 3 --list
  .\.venv\Scripts\python.exe scripts/main_account_readonly_mine.py --days 3 --groups "AI交流群" "token 重置狂蹬&AI交流"
  .\.venv\Scripts\python.exe scripts/main_account_readonly_mine.py --days 3 --groups "AI交流群" --summarize
"""
import argparse
import datetime
import hashlib
import json
import logging
import re
import sqlite3
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'vendor/WeChatDataAnalysis/src'))

import core
import knowledge_base
import local_source
from vault import crypt
from wechat_decrypt_tool.wechat_decrypt import WeChatDatabaseDecryptor

logging.disable(logging.CRITICAL)


def scrub_pii(text: str) -> str:
    """Local pre-redaction before any optional LLM call: strip phones, emails, wxids, query tokens."""
    t = re.sub(r'\bwxid_[A-Za-z0-9_-]+\b', '[wxid]', text)
    t = re.sub(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', '[email]', t)
    t = re.sub(r'(?<!\d)1[3-9]\d{9}(?!\d)', '[phone]', t)
    t = re.sub(r'([?&](?:token|key|uin|api_uid|sign|sid|cookie|sharer_shareinfo[^=]*))=[^&\s]+', r'\1=[redacted]', t, flags=re.I)
    t = re.sub(r'@[^\s\u2005]{1,24}\u2005', '@某群友 ', t)
    return t


def load_main_source(use_default=False):
    if use_default:
        kp, sp = core.DATA / 'wechat-key.dpapi', core.DATA / 'local-source.json'
    else:
        kp, sp = core.DATA / 'wechat-key-main.dpapi', core.DATA / 'local-source-main.json'
    if not (kp.exists() and sp.exists()):
        raise SystemExit(
            f'未找到完整的主号只读凭据（{kp.name} / {sp.name}）。'
            '为防误读小号，脚本不会静默回退；若在独立主力机运行请显式传 --use-default-account。'
        )
    key = crypt(kp.read_bytes(), True).decode()
    settings = json.loads(sp.read_text('utf-8'))
    return key, Path(settings['db_storage']), settings.get('account', 'unknown')


def open_readonly_snapshot(key, src: Path):
    td = tempfile.TemporaryDirectory(prefix='mine-', dir=core.DATA)
    out = Path(td.name) / src.name
    reader = WeChatDatabaseDecryptor(key)
    ok = reader.decrypt_database(str(src), str(out))
    if not ok or reader.last_result.get('source_changed_during_read'):
        td.cleanup()
        raise RuntimeError(f'只读快照解密失败或读取期间数据库发生变动：{src.name}')
    conn = sqlite3.connect(f'file:{out.as_posix()}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    return td, conn


def list_chatrooms(key, store: Path):
    td, c = open_readonly_snapshot(key, store / 'contact/contact.db')
    try:
        rows = c.execute(
            "SELECT username, nick_name, remark FROM contact WHERE username LIKE '%@chatroom'"
        ).fetchall()
        return [
            {'remote_id': r['username'], 'name': r['remark'] or r['nick_name'] or r['username']}
            for r in rows
        ]
    finally:
        c.close()
        td.cleanup()


def read_recent_messages(key, store: Path, remote_id: str, since_ts: int):
    table = 'Msg_' + hashlib.md5(remote_id.encode()).hexdigest()
    items = []
    for db_path in sorted((store / 'message').glob('message_*.db')):
        if not db_path.stem.removeprefix('message_').isdigit():
            continue
        td, c = open_readonly_snapshot(key, db_path)
        try:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            for row in c.execute(
                f'SELECT create_time, local_type, compress_content, message_content FROM "{table}" '
                f'WHERE create_time>=? AND (local_type & 4294967295) IN (1, 49) ORDER BY create_time',
                (since_ts,),
            ):
                r = dict(row)
                kind = int(r['local_type']) & 0xFFFFFFFF
                body = local_source.decode(r.get('compress_content') or r.get('message_content'))
                if ':\n' in body:
                    prefix, rem = body.split(':\n', 1)
                    if prefix.startswith('wxid_'):
                        body = rem
                if kind == 49:
                    try:
                        xml = ET.fromstring(body)
                        title = xml.findtext('.//appmsg/title', '')
                        url = xml.findtext('.//appmsg/url', '')
                        body = '\n'.join(x for x in (title, url) if x)
                    except ET.ParseError:
                        continue
                body = body.strip()
                if len(body) < 12 or 'support.weixin.qq.com/cgi-bin/mmsupport-bin' in body:
                    continue
                ts = int(r['create_time'])
                t = datetime.datetime.fromtimestamp(ts).strftime('%m-%d %H:%M')
                items.append((ts, f'[{t}] {scrub_pii(body[:350])}'))
        finally:
            c.close()
            td.cleanup()
    items.sort(key=lambda x: x[0])
    return [x[1] for x in items]


def main():
    parser = argparse.ArgumentParser(description='微信主号纯只读干货采矿工具（无任何发送功能）')
    parser.add_argument('--days', type=int, default=3, help='提取最近 N 天记录（默认 3 天）')
    parser.add_argument('--list', action='store_true', help='仅列出主号里的 AI 相关群名')
    parser.add_argument('--groups', nargs='*', default=[], help='要只读采矿的群名或稳定群 ID（@chatroom）列表')
    parser.add_argument('--use-default-account', action='store_true', help='在主力电脑独立部署时读取默认 wechat-key.dpapi')
    parser.add_argument('--summarize', action='store_true', help='本地脱敏后调用模型提炼成干货并投递到云盘前沿收件箱')
    args = parser.parse_args()

    key, store, account = load_main_source(use_default=args.use_default_account)
    rooms = list_chatrooms(key, store)
    if args.list or not args.groups:
        print(f'主号（{account}）共检测到 {len(rooms)} 个群，含 AI/技术关键词的群如下：')
        for r in rooms:
            if any(k in r['name'].lower() for k in ('ai', 'claude', 'gpt', 'token', '营地', 'aigc', '学习', '技术')):
                print(f"  - {r['name']} ({r['remote_id']})")
        return

    since_ts = int((core.now() - datetime.timedelta(days=args.days)).timestamp())
    today = core.now().strftime('%Y-%m-%d')
    out_dir = core.DATA / 'main_mine'
    out_dir.mkdir(parents=True, exist_ok=True)

    collected = []
    for idx, target in enumerate(args.groups, 1):
        if target.endswith('@chatroom'):
            matched = [r for r in rooms if r['remote_id'] == target]
        else:
            matched = [r for r in rooms if r['name'] == target]
        if len(matched) == 0:
            print(f'[跳过] 未找到群：{target}')
            continue
        if len(matched) > 1:
            ids = ', '.join(x['remote_id'] for x in matched)
            raise SystemExit(f'群名「{target}」存在重名歧义（{ids}），请改传准确稳定群 ID（@chatroom）')
        msgs = read_recent_messages(key, store, matched[0]['remote_id'], since_ts)
        print(f'[已只读提取] {matched[0]["name"]}：近 {args.days} 天脱敏有效片段 {len(msgs)} 条')
        if msgs:
            # 发给模型前不暴露真实来源群名，仅标号
            collected.append(f'=== 外部技术群样本 #{idx}（已本地脱敏）===\n' + '\n'.join(msgs[-250:]))

    if not collected:
        print('指定群在近几天没有可提取的实质内容。')
        return

    raw_path = out_dir / f'{today}_raw_extract.txt'
    raw_text = '\n\n'.join(collected)
    raw_path.write_text(raw_text, encoding='utf-8')
    print(f'本机暂存完成（已脱敏、不上传）：{raw_path}')

    if args.summarize:
        sys_prompt = (
            '你是 AI 社群干货提炼编辑。请从以下已本地脱敏的外部 AI 讨论片段中，'
            '只提炼真正有复用价值的【新工具/开源项目、模型实测结论、防封/额度避坑技巧】。\n'
            '硬规矩：严禁保留任何群友昵称、微信号、个人隐私、广告、闲聊；'
            '每条写清「是什么 + 实测结论/用法 + 链接（如有）」，输出干净 Markdown，800 字以内。'
        )
        digest = core.llm(sys_prompt, raw_text[:22000], max_tokens=1800)
        primary, _ = knowledge_base.resolve_dirs()
        inbox = primary / '10-前沿素材收件箱'
        inbox.mkdir(parents=True, exist_ok=True)
        md_path = inbox / f'{today}_主号只读采矿精选.md'
        md_path.write_text(
            f'# {today} 外部 AI 群只读采矿精选（已脱敏）\n\n> 提取窗口：近 {args.days} 天｜纯只读提炼，不含发言人隐私\n\n{digest.strip()}\n',
            encoding='utf-8',
        )
        print(f'已投递脱敏干货到云盘前沿收件箱：{md_path}')


if __name__ == '__main__':
    main()
