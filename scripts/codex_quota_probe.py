"""Read-only local Codex quota probe for codex_reset_watch.

Outputs a single JSON object to stdout compatible with codex_watch.evaluate_probe_payload().
Primary source: official `codex app-server --stdio` JSON-RPC `account/rateLimits/read`.
Fallback source: latest `~/.codex/sessions/**/*.jsonl` rate_limits snapshot (read-only).

Never logs or emits auth tokens, API keys, or account IDs.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

TZ = timezone(timedelta(hours=8))
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _format_iso(ts) -> str:
    if ts is None or ts == '':
        return ''
    try:
        return datetime.fromtimestamp(float(ts), TZ).isoformat(timespec='seconds')
    except Exception:
        return ''


def _format_short(ts) -> str:
    if ts is None or ts == '':
        return ''
    try:
        return datetime.fromtimestamp(float(ts), TZ).strftime('%m-%d %H:%M')
    except Exception:
        return ''


def _window_fields(win: dict | None) -> tuple[float | None, str, str]:
    if not isinstance(win, dict):
        return None, '', ''
    used = win.get('usedPercent')
    if used is None:
        used = win.get('used_percent')
    if used is None:
        return None, '', ''
    rem = round(max(0.0, min(100.0, 100.0 - float(used))), 1)
    reset_raw = win.get('resetsAt')
    if reset_raw is None:
        reset_raw = win.get('resets_at')
    return rem, _format_iso(reset_raw), _format_short(reset_raw)


def extract_quota_payload(rate_limits: dict, reset_credits: dict | None = None, probe_source: str = 'app_server') -> dict:
    """Convert raw Codex rateLimits payload into codex_watch probe JSON without leaking secrets."""
    if not isinstance(rate_limits, dict):
        raise ValueError('rateLimits 对象无效')

    sec_rem, sec_iso, sec_short = _window_fields(rate_limits.get('secondary'))
    pri_rem, pri_iso, pri_short = _window_fields(rate_limits.get('primary'))

    if sec_rem is not None:
        remaining_pct = sec_rem
        reset_at = sec_iso
        window_label = 'weekly'
    elif pri_rem is not None:
        remaining_pct = pri_rem
        reset_at = pri_iso
        window_label = '5h'
    else:
        raise ValueError('未找到 primary 或 secondary 配额字段')

    credits_count = 0
    if isinstance(reset_credits, dict):
        try:
            credits_count = max(0, int(reset_credits.get('availableCount') or 0))
        except (TypeError, ValueError):
            credits_count = 0

    note_parts = []
    if sec_rem is not None:
        part = f'7天周额度余 {sec_rem:.0f}%'
        if sec_short:
            part += f'（预计 {sec_short} 重置）'
        note_parts.append(part)
    if pri_rem is not None:
        part = f'5h窗口余 {pri_rem:.0f}%'
        if pri_short:
            part += f'（预计 {pri_short} 重置）'
        note_parts.append(part)
    if credits_count > 0:
        note_parts.append(f'可用重置券 {credits_count} 张')

    plan_type = str(rate_limits.get('planType') or rate_limits.get('plan_type') or '').strip()
    out = {
        'remaining_pct': remaining_pct,
        'reset_at': reset_at,
        'reset_credits_count': credits_count,
        'window_label': window_label,
        'probe_source': probe_source,
        'note': '；'.join(note_parts),
    }
    if pri_rem is not None:
        out['primary_remaining_pct'] = pri_rem
        out['primary_reset_at'] = pri_iso
    if plan_type:
        out['plan_type'] = plan_type
    return out


def _find_codex_exe() -> str | None:
    exe = shutil.which('codex')
    if exe:
        return exe
    for cand in (
        Path.home() / 'AppData' / 'Local' / 'Programs' / 'OpenAI' / 'Codex' / 'bin' / 'codex.exe',
    ):
        if cand.is_file():
            return str(cand)
    return None


def probe_via_app_server(timeout_sec: float = 12.0) -> dict:
    """Query live rate limits via official `codex app-server --stdio` JSON-RPC."""
    exe = _find_codex_exe()
    if not exe:
        raise FileNotFoundError('未找到 codex CLI 可执行文件')

    proc = subprocess.Popen(
        [exe, 'app-server', '--stdio'],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        errors='replace',
        creationflags=CREATE_NO_WINDOW,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        reqs = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'wga-codex-probe', 'version': '1.0'}}},
            {'jsonrpc': '2.0', 'method': 'initialized', 'params': {}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'account/rateLimits/read', 'params': {}},
        ]
        for obj in reqs:
            proc.stdin.write(json.dumps(obj) + '\n')
        proc.stdin.flush()

        deadline = time.monotonic() + max(2.0, float(timeout_sec))
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            text = line.strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            if msg.get('id') != 2:
                continue
            if 'error' in msg:
                err_msg = msg['error'].get('message') if isinstance(msg['error'], dict) else str(msg['error'])
                raise RuntimeError(f'app-server 返回错误：{err_msg}')
            res = msg.get('result') or {}
            rl = res.get('rateLimits')
            if not isinstance(rl, dict):
                by_id = res.get('rateLimitsByLimitId') or {}
                rl = by_id.get('codex') if isinstance(by_id, dict) else None
            if not isinstance(rl, dict):
                raise RuntimeError('app-server 未返回 rateLimits 数据')
            return extract_quota_payload(rl, res.get('rateLimitResetCredits'), probe_source='app_server')
        raise TimeoutError('等待 codex app-server 响应超时')
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def probe_via_sessions(sessions_dir: Path | None = None, max_age_sec: int = 1800) -> dict:
    """Fallback: read latest fresh rate_limits snapshot from local Codex session JSONL files."""
    root = sessions_dir or (Path.home() / '.codex' / 'sessions')
    if not root.is_dir():
        raise FileNotFoundError('未找到本地 Codex sessions 目录')
    now_ts = time.time()
    files = sorted(root.rglob('*.jsonl'), key=lambda f: f.stat().st_mtime, reverse=True)[:10]
    for fpath in files:
        try:
            if max_age_sec > 0 and (now_ts - fpath.stat().st_mtime) > max_age_sec:
                continue
            lines = fpath.read_text(encoding='utf-8', errors='replace').splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if 'rate_limits' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            rl = (obj.get('payload') or {}).get('rate_limits') if isinstance(obj.get('payload'), dict) else None
            if not isinstance(rl, dict):
                rl = obj.get('rate_limits')
            if isinstance(rl, dict) and (rl.get('secondary') or rl.get('primary')):
                return extract_quota_payload(rl, None, probe_source='session_fallback')
    raise RuntimeError('本地 Codex sessions 中未找到近期可用 rate_limits 记录')


def run_probe(timeout_sec: float = 12.0) -> dict:
    try:
        return probe_via_app_server(timeout_sec=timeout_sec)
    except Exception as primary_err:
        try:
            return probe_via_sessions()
        except Exception as fallback_err:
            raise RuntimeError(f'app-server 失败({primary_err}); sessions 回退失败({fallback_err})') from None


def main() -> int:
    try:
        payload = run_probe()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
