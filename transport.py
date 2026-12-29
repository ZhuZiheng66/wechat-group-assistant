"""Conservative foreground-only Windows transport for this local application.
Never switches chats or steals focus. OCR title + empty draft + foreground checks
precede input. A send with uncertain outcome is never retried automatically.
"""
import ctypes
import random
import re
import threading
import time
import unicodedata
from pathlib import Path
import core

try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

LOCK=threading.Lock()
ENGINE=None


def _log_ocr_diag(msg):
    try:
        log = core.DATA / 'ocr-debug.log'
        if log.exists() and log.stat().st_size >= 1024 * 1024:
            log.replace(log.with_suffix('.log.1'))
        with log.open('a', encoding='utf-8') as f:
            f.write(f'{core.now().isoformat()} | {msg}\n')
    except Exception:
        pass

class NotReady(ValueError): pass
class Uncertain(ValueError): pass

def norm(text):
    return re.sub(r'[^\w\u4e00-\u9fff]','',unicodedata.normalize('NFKC',text).lower())

def title_matches(observed,expected):
    observed=re.sub(r'[（(]\s*\d+\s*[）)]\s*$','',observed.strip())
    return norm(observed)==norm(expected)


def _match_title_parts(titles, expected):
    parts=sorted(titles,key=lambda r:min(p[0] for p in r[0]))
    joined=' '.join(r[1] for r in parts)
    if parts and all(float(r[2])>=.80 for r in parts) and title_matches(joined, expected):
        return True
    # Weixin 4.2 top bar may include adjacent sidebar text; check any high-confidence segment
    for r in parts:
        if float(r[2])>=.80 and title_matches(str(r[1]), expected):
            return True
    return False

def ocr(img):
    global ENGINE
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR
    if ENGINE is None: ENGINE=RapidOCR(intra_op_num_threads=2,inter_op_num_threads=1)
    result,_=ENGINE(np.array(img))
    return result or []

def idle_seconds():
    from ctypes import wintypes
    class LastInput(ctypes.Structure):
        _fields_=[('cbSize',wintypes.UINT),('dwTime',wintypes.DWORD)]
    value=LastInput();value.cbSize=ctypes.sizeof(value)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(value))
    return ((ctypes.windll.kernel32.GetTickCount()-value.dwTime)&0xffffffff)/1000

def foreground():
    import win32gui,win32process,psutil
    hwnd=win32gui.GetForegroundWindow()
    _,pid=win32process.GetWindowThreadProcessId(hwnd)
    try: exe=Path(psutil.Process(pid).exe())
    except (psutil.Error,OSError): raise NotReady('无法确认前台进程')
    if exe.name.lower()!='weixin.exe' or win32gui.GetWindowText(hwnd)!='微信':
        raise NotReady('等待微信主窗口处于前台；程序不会抢占其他窗口')
    if win32gui.IsIconic(hwnd): raise NotReady('微信已最小化')
    rect=win32gui.GetWindowRect(hwnd)
    if rect[2]-rect[0]<700 or rect[3]-rect[1]<500: raise NotReady('微信窗口过小，无法可靠核对')
    return hwnd,rect

def check(group,expected_hwnd=None):
    from PIL import ImageGrab
    hwnd,rect=foreground()
    if expected_hwnd is not None and hwnd!=expected_hwnd: raise Uncertain('前台窗口发生变化，已停止发送')
    image=ImageGrab.grab(bbox=rect)
    w,h=image.size
    # Calibrated for Weixin 4.1 / 4.2 on both narrow windows and 2.5K maximized screens.
    titles=ocr(image.crop((int(w*.08),0,int(w*.86),int(h*.10))))
    if not _match_title_parts(titles, group['name']):
        detail='当前聊天标题未通过核对：'+repr([(r[1],round(float(r[2]),2)) for r in titles])
        _log_ocr_diag(f'TITLE_FAIL rect={rect} size={image.size} expected={group["name"]!r} {detail}')
        raise NotReady(detail)
    bx,by=int(w*.80),int(h*.86)
    bottom=ocr(image.crop((bx,by,w,h)))
    send_hit=next((r for r in bottom if '发送' in r[1] and float(r[2])>=.75), None)
    if not send_hit:
        detail='未识别到发送按钮，窗口布局未通过检查：'+repr([(r[1],round(float(r[2]),2)) for r in bottom])
        _log_ocr_diag(f'SEND_BTN_FAIL rect={rect} size={image.size} {detail}')
        raise NotReady(detail)
    box=send_hit[0]
    cx=rect[0]+bx+int(sum(p[0] for p in box)/len(box))
    cy=rect[1]+by+int(sum(p[1] for p in box)/len(box))
    return hwnd,rect,image,(cx,cy)

def _find_weixin_window():
    import win32gui, win32process, psutil
    found=[]
    def cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd): return True
            if win32gui.GetWindowText(hwnd)!='微信': return True
            _, pid=win32process.GetWindowThreadProcessId(hwnd)
            if Path(psutil.Process(pid).exe()).name.lower()=='weixin.exe':
                found.append(hwnd)
        except Exception:
            pass
        return True
    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        pass
    return found[0] if found else None


def _activate_window(hwnd):
    import win32gui, win32con, win32process
    user32 = ctypes.windll.user32
    cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
    fg_hwnd = win32gui.GetForegroundWindow()
    fg_tid = win32process.GetWindowThreadProcessId(fg_hwnd)[0] if fg_hwnd else 0
    target_tid = win32process.GetWindowThreadProcessId(hwnd)[0]
    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
        if target_tid and target_tid != cur_tid:
            attached_tgt = bool(user32.AttachThreadInput(target_tid, cur_tid, True))
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(.25)
    except Exception:
        pass
    finally:
        if attached_tgt:
            user32.AttachThreadInput(target_tid, cur_tid, False)
        if attached_fg:
            user32.AttachThreadInput(fg_tid, cur_tid, False)


def _ensure_group_open(group):
    import pyautogui as ui
    import pyperclip
    import win32gui
    prev_hwnd = win32gui.GetForegroundWindow()
    wx_hwnd = _find_weixin_window()
    if not wx_hwnd:
        raise NotReady('未找到已打开的微信主窗口（请取消托盘隐藏）')
    switched = (prev_hwnd != wx_hwnd)
    if switched:
        _activate_window(wx_hwnd)
    try:
        return prev_hwnd, switched, *check(group)
    except NotReady as first_err:
        if '当前聊天标题未通过核对' not in str(first_err):
            if switched and prev_hwnd:
                _activate_window(prev_hwnd)
            raise
        # Auto-navigate to the target group via Ctrl+F search, then re-verify with strict OCR
        old_clip = pyperclip.paste()
        try:
            pyperclip.copy(group['name'])
            ui.hotkey('ctrl', 'f'); time.sleep(.25)
            ui.hotkey('ctrl', 'a'); ui.hotkey('ctrl', 'v'); time.sleep(.55)
            ui.press('enter'); time.sleep(.45)
        finally:
            pyperclip.copy(old_clip)
        try:
            return prev_hwnd, switched, *check(group)
        except Exception:
            if switched and prev_hwnd:
                _activate_window(prev_hwnd)
            raise


def send_once(group,text):
    import pyautogui as ui
    import pyperclip
    import win32gui
    if len(text)>1800: raise NotReady('回复超过1800字，请在管理页人工处理')
    if not text.strip(): raise NotReady('禁止发送空消息')
    with LOCK:
        if idle_seconds()<2: raise NotReady('等待键鼠空闲')
        time.sleep(random.uniform(0.4, 1.0))
        if idle_seconds()<2: raise NotReady('等待键鼠空闲')
        prev_hwnd, switched, hwnd, rect, img, send_pos = _ensure_group_open(group)
        w,h=img.size
        old_clip=pyperclip.paste()
        touched=False
        try:
            ui.click(rect[0]+int(w*.55),rect[1]+int(h*.88))
            if win32gui.GetForegroundWindow()!=hwnd: raise NotReady('输入前焦点变化')
            pyperclip.copy('')
            ui.hotkey('ctrl','a');ui.hotkey('ctrl','c');time.sleep(.15)
            if pyperclip.paste().strip(): raise NotReady('输入框内有草稿，未覆盖')
            _,_,_,send_pos=check(group,hwnd)
            pyperclip.copy(text);touched=True
            ui.hotkey('ctrl','v');time.sleep(.2)
            if win32gui.GetForegroundWindow()!=hwnd: raise Uncertain('粘贴后焦点变化；请人工检查草稿')
            pyperclip.copy('');ui.hotkey('ctrl','a');ui.hotkey('ctrl','c');time.sleep(.15)
            if pyperclip.paste().replace('\r\n','\n')!=text.replace('\r\n','\n'):
                raise Uncertain('输入框文本校验失败；没有点击发送')
            _,_,_,send_pos=check(group,hwnd)
            if win32gui.GetForegroundWindow()!=hwnd: raise Uncertain('发送前焦点变化')
            ui.click(send_pos[0], send_pos[1])
            _log_ocr_diag(f'SENT_OK group={group["name"]!r} len={len(text)} switched={switched} click={send_pos}')
            return True
        except NotReady as e:
            if touched: raise Uncertain(str(e)+'；已保留草稿，禁止自动重试') from None
            raise
        except Uncertain: raise
        except Exception as exc:
            _log_ocr_diag(f'SEND_EXC {type(exc).__name__}: {exc}')
            if touched: raise Uncertain('发送结果不确定，禁止自动重试') from None
            raise NotReady('发送前检查失败，请检查窗口状态') from None
        finally:
            pyperclip.copy(old_clip)
            if switched and prev_hwnd and prev_hwnd != hwnd:
                time.sleep(.2)
                _activate_window(prev_hwnd)

DELIVERY_LOCK = threading.Lock()


def deliver_pending():
    if not DELIVERY_LOCK.acquire(False):
        return
    try:
        return _deliver_pending()
    finally:
        DELIVERY_LOCK.release()


def _deliver_pending():
    import send_guard
    cfg=core.config()
    if cfg['paused'] or cfg['transport'] not in ('foreground_ocr','background_native'): return
    today_prefix=core.now().strftime('%Y-%m-%d')
    with core.db() as c:
        c.execute("BEGIN IMMEDIATE")
        rows=c.execute("SELECT o.* FROM outbox o JOIN groups g ON g.id=o.group_id WHERE o.status='draft' AND o.kind IN ('answer','daily','warmup_auto','warmup_manual','codex_watch','ai_radar') AND g.enabled=1 AND g.reply_enabled=1 ORDER BY o.id LIMIT 20").fetchall()
        item=None
        group=None
        for cand in rows:
            d=dict(cand)
            if len(d['content'] or '')>1800 or not (d['content'] or '').strip():
                c.execute("UPDATE outbox SET status='failed',error='正文为空或超过 1800 字上限，已自动中止以防阻塞队列' WHERE id=?",(d['id'],))
                continue
            if d['kind']=='daily':
                if not cfg.get('daily_send') or not str(d['created']).startswith(today_prefix):
                    c.execute("UPDATE outbox SET status='cancelled',error='每日自动发群已关闭或草稿已跨天过期' WHERE id=?",(d['id'],))
                    continue
            elif d['kind']=='warmup_auto':
                if not (cfg.get('warmup_enabled') and cfg.get('warmup_send')) or not str(d['created']).startswith(today_prefix):
                    c.execute("UPDATE outbox SET status='cancelled',error='自动暖群发送已关闭或草稿已跨天过期' WHERE id=?",(d['id'],))
                    continue
            elif d['kind']=='warmup_manual':
                if not str(d['created']).startswith(today_prefix):
                    c.execute("UPDATE outbox SET status='cancelled',error='人工确认的暖群草稿已跨天过期' WHERE id=?",(d['id'],))
                    continue
            elif d['kind']=='codex_watch':
                is_manual=str(d.get('ref') or '').startswith('codex_watch_manual:')
                if not str(d['created']).startswith(today_prefix) or (not is_manual and not cfg.get('codex_watch_auto_send')):
                    c.execute("UPDATE outbox SET status='cancelled',error='Codex 自动发群已关闭或草稿已跨天过期' WHERE id=?",(d['id'],))
                    continue
            elif d['kind']=='ai_radar':
                is_manual=str(d.get('ref') or '').startswith('ai_radar_manual:')
                if not str(d['created']).startswith(today_prefix) or (not is_manual and not cfg.get('ai_radar_auto_send')):
                    c.execute("UPDATE outbox SET status='cancelled',error='AI 新工具短报自动发群已关闭或草稿已跨天过期' WHERE id=?",(d['id'],))
                    continue
            allowed, guard_code, guard_reason = send_guard.check_send_allowed(
                group_id=d['group_id'], content=d['content'], kind=d['kind'],
                ref=d.get('ref',''), outbox_id=d['id'], conn=c,
            )
            if not allowed:
                if guard_code=='blocked_dup':
                    c.execute("UPDATE outbox SET status='cancelled',error=? WHERE id=?",(guard_reason,d['id']))
                    c.execute('INSERT INTO events(created,level,text) VALUES (?,?,?)',(core.now().isoformat(),'error',f'发送硬门已拦截重复内容：{guard_reason}'))
                else:
                    c.execute("UPDATE outbox SET error=? WHERE id=?",(guard_reason,d['id']))
                continue
            item=d
            group=dict(c.execute('SELECT * FROM groups WHERE id=?',(item['group_id'],)).fetchone())
            c.execute("UPDATE outbox SET status='sending',error=NULL WHERE id=?",(item['id'],))
            break
        if not item: return
    try:
        if cfg['transport']=='background_native':
            import background_transport
            background_transport.send(group,item['content'])
        else:
            send_once(group,item['content'])
    except NotReady as exc:
        with core.db() as c: c.execute("UPDATE outbox SET status='draft',error=? WHERE id=?",(str(exc),item['id']))
        return False
    except Exception as exc:
        with core.db() as c:
            c.execute("UPDATE outbox SET status='uncertain',error=? WHERE id=?",(str(exc),item['id']))
            send_guard.record_send(conn=c,group_id=item['group_id'],content=item['content'],status='uncertain',kind=item['kind'],ref=item.get('ref',''),outbox_id=item['id'],reason=str(exc))
        core.event('发送暂停：'+str(exc),'error');return False
    # Independently verify the exact outgoing text in the same group's source DB.
    import local_source
    for _ in range(6):
        time.sleep(2)
        try:
            result=local_source.read_group(group)
            matches=[r for r in result['rows'] if r['is_self'] and r['text'].replace('\r\n','\n')==item['content'].replace('\r\n','\n') and r['timestamp']>=core.timestamp(item['created'])-2]
            if matches:
                # A new inbound message may arrive while outgoing verification reads
                # the source. Persist its dispatch job atomically with ingestion.
                core.ingest(group['id'],result['rows'],enqueue=True,trusted_source=True)
                with core.db() as c:
                    c.execute("UPDATE outbox SET status='sent',error=NULL WHERE id=?",(item['id'],))
                    c.execute("UPDATE inbox SET state='sent' WHERE message_id=?",(item['ref'],))
                    send_guard.record_send(conn=c,group_id=item['group_id'],content=item['content'],status='sent',kind=item['kind'],ref=item.get('ref',''),outbox_id=item['id'])
                break
        except Exception:
            continue
    else:
        with core.db() as c:
            c.execute("UPDATE outbox SET status='uncertain',error='未在源记录确认；不自动重试' WHERE id=?",(item['id'],))
            send_guard.record_send(conn=c, group_id=item['group_id'], content=item['content'],
                                   status='uncertain', kind=item['kind'], ref=item.get('ref',''),
                                   outbox_id=item['id'], reason='未在源记录确认')
        core.event('发送结果尚未确认，请在微信群核对；不会自动重发','error')
        return False
    core.event(group['name']+'：答复已发送并在原群消息记录核验')
