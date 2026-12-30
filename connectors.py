"""Read-only adapter for pinned WeChatDataAnalysis API; outgoing transport is fail-closed."""
import json
import threading
from urllib.parse import urlparse
import requests
import core

SYNC_LOCK = threading.Lock()

def wda(path, **params):
    cfg=core.config()
    url=cfg['wda_url'].rstrip('/')
    if urlparse(url).hostname not in ('localhost','127.0.0.1','::1'):
        raise ValueError('历史数据服务必须运行在本机')
    if cfg['account']: params['account']=cfg['account']
    try:
        r=requests.get(url+path, params=params,timeout=(3,60),allow_redirects=False)
        if r.is_redirect or not r.ok: raise ValueError(f'历史数据接口 HTTP {r.status_code}')
        data=r.json()
        if data.get('status')=='error': raise ValueError('历史数据服务未就绪：请先在数据工具中加载微信账号')
        return data
    except requests.RequestException:
        raise ValueError('未连接本地历史服务（默认 10392 端口）。请先配置 WeChatDataAnalysis，或导入 JSON 记录。') from None

def discover():
    return [dict(remote_id=x['username'],name=x['name']) for x in wda('/api/chat/sessions',limit=2000,preview='none').get('sessions',[]) if x.get('isGroup')]

def normalize(m):
    content=m.get('content','')
    if m.get('url'): content+='\n'+str(m['url'])
    # First version indexes text, link cards and quotes; no pretend OCR/ASR.
    if m.get('renderType') in ('image','video','voice','emoji','file'): return None
    return dict(id=m.get('serverIdStr') or m.get('id'), timestamp=m['createTime'],
                sender=m.get('senderDisplayName') or m.get('senderUsername') or '未知',
                sender_id=m.get('senderUsername',''),text=content,is_self=m.get('isSent',False),
                mentions=m.get('atUsernames',[]))

def sync_group(gid, full=False, quiet=False):
    if not SYNC_LOCK.acquire(False): raise ValueError('已有同步任务进行中')
    try:
        with core.db() as c:
            row=c.execute('SELECT * FROM groups WHERE id=?',(gid,)).fetchone()
            if not row: raise ValueError('群不存在')
            g=dict(row)
            if not g['enabled']: raise ValueError('群已停用')
            latest=c.execute('SELECT max(ts) FROM messages WHERE group_id=?',(gid,)).fetchone()[0]
        import local_source
        if local_source.available():
            result=local_source.read_group(g)
            new_ids=core.ingest(gid,result['rows'],trusted_source=True,enqueue=bool(not full and g['live_after']))
            with core.db() as c:
                c.execute('UPDATE groups SET remote_id=?,synced_at=?,sync_error=NULL WHERE id=?',
                          (result['remote_id'],core.now().isoformat(),gid))
            if not core.config()['bot_id']: core.save_config({'bot_id':result['bot_id']})
            if new_ids or not quiet:
                core.event(f'{g["name"]}：本地同步新增 {len(new_ids)} 条；当前快照 {result["total"]} 条，跳过 {result["skipped"]} 条非文本/不支持消息')
            return dict(added=len(new_ids),total=result['total'],skipped=result['skipped'],source='local')
        remote=g['remote_id']
        if not remote:
            candidates=[x for x in discover() if x['name']==g['name']]
            if len(candidates)!=1: raise ValueError('未唯一匹配到群名，请在设置中填入该群稳定 ID')
            remote=candidates[0]['remote_id']
            with core.db() as c: c.execute('UPDATE groups SET remote_id=? WHERE id=?',(remote,gid))
        offset=0; count=0; new_ids=[]; completed=False
        for _ in range(400):
            from supervisor import SUPERVISOR
            SUPERVISOR.progress()
            batch=wda('/api/chat/messages',username=remote,limit=500,offset=offset,order='desc').get('messages',[])
            rows=[normalize(m) for m in batch]
            added=core.ingest(gid,[m for m in rows if m],trusted_source=True,enqueue=bool(not full and g['live_after']))
            new_ids+=added; count+=len(added); offset+=len(batch)
            if not batch or len(batch)<500 or (not full and latest and min(m['createTime'] for m in batch)<latest-600):
                completed=True; break
        if not completed: raise ValueError('达到单次 20 万条同步上限；本次已保存的记录仍保留，历史完整性尚未验证')
        with core.db() as c:
            c.execute('UPDATE groups SET synced_at=?,sync_error=NULL WHERE id=?',(core.now().isoformat(),gid))
        if count or not quiet:
            core.event(f'{g["name"]}：同步新增 {count} 条文本/链接记录')
        return dict(added=count)
    except Exception as exc:
        with core.db() as c: c.execute('UPDATE groups SET sync_error=? WHERE id=?',(str(exc),gid))
        raise
    finally: SYNC_LOCK.release()

def _strip_leading_mention(text):
    import re
    return re.sub(r'^(?:@[^\u2005\n]+\u2005\s*)+', '', str(text or '')).strip()


def process_incoming(mid, now_ts=None):
    cfg=core.config()
    if cfg['paused'] or not cfg['bot_id']: return None
    cur_ts=int(now_ts if now_ts is not None else core.now().timestamp())
    merged_rows=[]
    with core.db() as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT m.*,g.enabled,g.reply_enabled,g.live_after,COALESCE(g.aggregate_window_sec,0) AS aggregate_window_sec FROM messages m JOIN groups g ON g.id=m.group_id WHERE m.id=?',(mid,)).fetchone()
        if not row: return None
        r=dict(row)
        if not r['enabled'] or not r['reply_enabled'] or r['is_self'] or r['sender_id']==cfg['bot_id']: return None
        if r['ts']<=r['live_after'] or r['ts']<cur_ts-600: return None
        if cfg['bot_id'] not in json.loads(r['mentions']): return None

        window=max(0, min(int(r.get('aggregate_window_sec') or 0), 120))
        if window>0 and r.get('sender_id'):
            max_span=window*2
            existing=c.execute('SELECT state FROM inbox WHERE message_id=?',(mid,)).fetchone()
            if existing and existing['state']!='aggregating':
                return existing['state']
            # If an earlier anchor from the same immutable sender_id is currently aggregating, merge into it.
            anchor=c.execute('''SELECT m.id,m.ts FROM inbox i JOIN messages m ON m.id=i.message_id
                WHERE i.state='aggregating' AND m.group_id=? AND m.sender_id=? AND m.id!=?
                AND m.ts<=? AND ?-m.ts<=? ORDER BY m.ts ASC, m.rowid ASC LIMIT 1''',
                (r['group_id'],r['sender_id'],mid,r['ts'],r['ts'],max_span)).fetchone()
            if anchor:
                c.execute("INSERT OR REPLACE INTO inbox(message_id,state,error) VALUES (?,?,?)",
                          (mid,'merged','merged_into:'+anchor['id']))
                new_deadline=min(int(r['ts'])+window, int(anchor['ts'])+max_span)
                c.execute("UPDATE incoming_jobs SET ready_at=MAX(COALESCE(ready_at,0),?) WHERE message_id=? AND state='queued'",
                          (new_deadline,anchor['id']))
                return 'merged'

            # Anchor message: check whether more messages from the same sender are still within the debounce window.
            batch=c.execute('''SELECT * FROM messages WHERE group_id=? AND sender_id=? AND is_self=0
                AND ts>=? AND ts<=? ORDER BY ts ASC, rowid ASC''',
                (r['group_id'],r['sender_id'],r['ts'],r['ts']+max_span)).fetchall()
            latest_ts=max((int(x['ts']) for x in batch), default=int(r['ts']))
            deadline=min(latest_ts+window, int(r['ts'])+max_span)
            if cur_ts<deadline:
                c.execute("INSERT OR IGNORE INTO inbox(message_id,state,error) VALUES (?,?,NULL)",(mid,'aggregating'))
                c.execute('''INSERT INTO incoming_jobs(message_id,state,created,ready_at) VALUES (?,'queued',?,?)
                    ON CONFLICT(message_id) DO UPDATE SET state='queued', ready_at=excluded.ready_at''',
                    (mid,core.now().isoformat(),deadline))
                return 'aggregating'

            # Window elapsed: atomically transition anchor into processing and claim sibling messages.
            if existing and existing['state']=='aggregating':
                if not c.execute("UPDATE inbox SET state='processing' WHERE message_id=? AND state='aggregating'",(mid,)).rowcount:
                    return None
            else:
                if not c.execute('INSERT OR IGNORE INTO inbox VALUES (?, ?, NULL)',(mid,'processing')).rowcount:
                    return None
            merged_rows=[dict(x) for x in batch if int(x['ts'])<=deadline]
            for x in merged_rows:
                if x['id']==mid: continue
                if cfg['bot_id'] in json.loads(x['mentions'] or '[]'):
                    c.execute("INSERT OR IGNORE INTO inbox(message_id,state,error) VALUES (?,?,?)",
                              (x['id'],'merged','merged_into:'+mid))
        else:
            if not c.execute('INSERT OR IGNORE INTO inbox VALUES (?, ?, NULL)',(mid,'processing')).rowcount: return None

        recent=c.execute("SELECT count(*) FROM outbox WHERE group_id=? AND created>?",(r['group_id'],(core.now()-core.timedelta(minutes=1)).isoformat())).fetchone()[0]
        if recent>=3:
            c.execute("UPDATE inbox SET state='rate_limited' WHERE message_id=?",(mid,)); return 'rate_limited'

    if merged_rows:
        parts=[]
        for x in merged_rows:
            cleaned=_strip_leading_mention(x['text'])
            if cleaned: parts.append(cleaned)
        combined_text='\n'.join(parts) if parts else r['text']
        batch_ids=[x['id'] for x in merged_rows]
        max_ts=max(int(x['ts']) for x in merged_rows)
        img_window=max(90, int(r.get('aggregate_window_sec') or 0)*2+30)
    else:
        combined_text=r['text']
        batch_ids=[mid]
        max_ts=int(r['ts'])
        img_window=90

    try:
        quote=None
        with core.db() as c:
            for qmid in batch_ids:
                qrow=c.execute('SELECT * FROM message_quotes WHERE message_id=?',(qmid,)).fetchone()
                if qrow and qrow['quote_kind']==3:
                    quote=qrow
                    break
        if quote and quote['quote_kind']==3:
            import quoted_images
            try:
                picture=quoted_images.load(r['group_id'],quote['quote_id'])
                result=core.answer(r['group_id'],combined_text,image=picture,sender=r['sender'],sender_id=r['sender_id'],before_ts=r['ts'],exclude_id=r['id'])['answer']
            except core.UpstreamError:
                raise
            except ValueError as exc:
                result='暂时没能读取这张引用图片：'+str(exc)
        else:
            wants_image=any(k in combined_text for k in ('图','截图','照片','画面','报错','上面','这张','帮看','看看','界面'))
            recent_pic=None
            if (wants_image or len(merged_rows)>1) and r['sender_id']:
                import quoted_images
                recent_pic=quoted_images.load_recent_by_sender(r['group_id'],r['sender_id'],max_ts,window_sec=img_window)
            if recent_pic:
                try:
                    response=core.answer(r['group_id'],combined_text,image=recent_pic,sender=r['sender'],sender_id=r['sender_id'],before_ts=r['ts'],exclude_id=r['id'])
                except core.UpstreamError:
                    raise
                except ValueError:
                    response=core.answer(r['group_id'],combined_text,sender=r['sender'],sender_id=r['sender_id'],before_ts=r['ts'],exclude_id=r['id'])
            else:
                response=core.answer(r['group_id'],combined_text,sender=r['sender'],sender_id=r['sender_id'],before_ts=r['ts'],exclude_id=r['id'])
            result=response['answer']
        result=core.wechat_plain_text(core.clean_reply(result))
        if len(result)>1750:
            result=result[:1660]+'\n（内容较长，完整内容请在本地管理页查看）'
        with core.db() as c:
            c.execute('INSERT OR IGNORE INTO outbox(group_id,content,kind,ref,created) VALUES (?,?,?,?,?)',
                      (r['group_id'],result,'answer',mid,core.now().isoformat()))
            c.execute("UPDATE inbox SET state='draft' WHERE message_id=?",(mid,))
        core.event('已生成 @答疑并进入发送队列'+(f'（已聚合 {len(merged_rows)} 条连发消息）' if len(merged_rows)>1 else ''))
        return 'draft'
    except Exception as e:
        reason = str(e) if isinstance(e, core.UpstreamError) else type(e).__name__
        with core.db() as c:
            c.execute('BEGIN IMMEDIATE')
            job = c.execute("SELECT retries FROM incoming_jobs WHERE message_id=? AND state='processing'", (mid,)).fetchone()
            if isinstance(e, core.UpstreamError) and e.transient and job and job[0] < 2:
                import random
                delay = max(e.retry_after, 10 * 3 ** job[0] + random.randint(0, 4))
                due = max(cur_ts, int(core.now().timestamp())) + delay
                if due <= r['ts'] + 600:
                    c.execute("UPDATE incoming_jobs SET state='queued', ready_at=?, retries=retries+1 WHERE message_id=?", (due, mid))
                    c.execute("DELETE FROM inbox WHERE message_id=? AND state='processing'", (mid,))
                    c.execute("INSERT INTO events(created,level,text) VALUES (?,?,?)",
                              (core.now().isoformat(), 'warning', f'{reason}，{delay} 秒后重试答疑'))
                    return 'retry'
            c.execute("UPDATE inbox SET state='failed',error=? WHERE message_id=? AND state='processing'", (reason, mid))
        core.event('答疑生成失败：'+reason,'error')
        return 'failed'

def scheduler_tick(reference=None):
    cfg=core.config(); n=reference or core.now()
    if cfg['paused']: return
    with core.db() as c:
        groups=[dict(x) for x in c.execute('SELECT * FROM groups WHERE enabled=1')]
    for g in groups:
        from supervisor import SUPERVISOR
        SUPERVISOR.progress()
        if n.weekday()==cfg['weekly_day'] and n.strftime('%H:%M')>=cfg['weekly_time']:
            a,b=core.time_range('上周',n)
            with core.db() as c:
                existing=c.execute('SELECT 1 FROM reports WHERE group_id=? AND start=? AND end=?',(g['id'],a,b)).fetchone()
                has_messages=c.execute('SELECT 1 FROM messages WHERE group_id=? AND ts>=? AND ts<? LIMIT 1',(g['id'],a,b)).fetchone()
            if not existing and has_messages:
                try:
                    core.report(g['id'],a,b)
                    core.event(g['name']+'：周报已生成，可在本地预览；未发送')
                except Exception as e: core.event('周报生成失败：'+str(e),'error')
        if cfg.get('daily_enabled') and n.strftime('%H:%M')>=cfg.get('daily_time','22:30'):
            day_str=n.strftime('%Y-%m-%d')
            a=core.timestamp(day_str+'T00:00:00+08:00'); b=a+86400
            with core.db() as c:
                already_run=c.execute('SELECT 1 FROM daily_runs WHERE group_id=? AND day_key=?',(g['id'],day_str)).fetchone()
                has_messages=c.execute('SELECT 1 FROM messages WHERE group_id=? AND ts>=? AND ts<? AND is_self=0 LIMIT 1',(g['id'],a,b)).fetchone()
            if not already_run and has_messages:
                try:
                    rep=core.daily_report(g['id'],day_str,reference=n,export_md=True)
                    with core.db() as c:
                        if cfg.get('daily_send') and g['reply_enabled']:
                            c.execute('INSERT OR IGNORE INTO outbox(group_id,content,kind,ref,created) VALUES (?,?,?,?,?)',
                                      (g['id'],rep['content'][:1750],'daily','daily:'+g['id']+':'+day_str,n.isoformat()))
                            c.execute("INSERT OR REPLACE INTO daily_runs(group_id,day_key,status,created) VALUES (?,?,?,?)",
                                      (g['id'],day_str,'queued',n.isoformat()))
                        else:
                            c.execute("INSERT OR REPLACE INTO daily_runs(group_id,day_key,status,created) VALUES (?,?,?,?)",
                                      (g['id'],day_str,'preview',n.isoformat()))
                    core.event(g['name']+('：今日精华已生成并进入发送队列' if (cfg.get('daily_send') and g['reply_enabled']) else '：今日精华已生成并同步到云盘知识库（仅预览，未发群）'))
                except Exception as e: core.event('每日精华生成失败：'+str(e),'error')
        if cfg.get('warmup_enabled') and int(cfg.get('warmup_start_hour',10))<=n.hour<int(cfg.get('warmup_end_hour',22)):
            day_key=n.strftime('%Y-%m-%d')
            idle_sec=max(1,int(cfg.get('warmup_idle_hours',6)))*3600
            with core.db() as c:
                done_today=c.execute('SELECT 1 FROM warmup_logs WHERE group_id=? AND day_key=?',(g['id'],day_key)).fetchone()
                last_ts=c.execute('SELECT max(ts) FROM messages WHERE group_id=?',(g['id'],)).fetchone()[0]
            if not done_today and last_ts and (int(n.timestamp())-int(last_ts))>=idle_sec:
                try:
                    w=core.generate_warmup(g['id'],force=False,reference=n)
                    if not w.get('skipped'):
                        if cfg.get('warmup_send') and g['reply_enabled']:
                            with core.db() as c:
                                c.execute('INSERT OR IGNORE INTO outbox(group_id,content,kind,ref,created) VALUES (?,?,?,?,?)',
                                          (g['id'],w['content'][:1750],'warmup_auto','warmup:'+g['id']+':'+day_key,n.isoformat()))
                                c.execute("UPDATE warmup_logs SET status='queued' WHERE id=?",(w['id'],))
                            core.event(g['name']+'：今日冷场暖群已生成并进入发送队列')
                        else:
                            core.event(g['name']+'：今日冷场暖群已生成（仅预览，未发群）')
                except Exception as e: core.event('暖群生成失败：'+str(e),'error')

def register_standalone_jobs():
    import codex_watch
    import knowledge_distill
    import ai_radar
    import task_scheduler

    def _watch_enabled():
        c = core.config()
        return (not c.get('paused')) and bool(c.get('codex_watch_enabled'))

    def _watch_schedule():
        c = core.config()
        return (
            int(c.get('codex_watch_interval_sec', 300) or 300),
            str(c.get('codex_watch_cron', '') or '').strip(),
            int(c.get('codex_watch_jitter_sec', 20) or 0),
        )

    task_scheduler.SCHEDULER.register(
        'codex_reset_watch',
        codex_watch.check_once,
        interval_sec=300,
        jitter_sec=20,
        max_failures=5,
        enabled_fn=_watch_enabled,
        schedule_fn=_watch_schedule,
    )

    def _kb_auto_enabled():
        c = core.config()
        return (not c.get('paused')) and bool(c.get('kb_auto_enabled', False))

    def _kb_auto_schedule():
        c = core.config()
        return (
            int(c.get('kb_auto_interval_sec', 21600) or 21600),
            '',
            60,
        )

    task_scheduler.SCHEDULER.register(
        'kb_auto_distill',
        knowledge_distill.distill_all,
        interval_sec=21600,
        jitter_sec=60,
        max_failures=5,
        enabled_fn=_kb_auto_enabled,
        schedule_fn=_kb_auto_schedule,
    )

    def _ai_radar_enabled():
        c = core.config()
        return (not c.get('paused')) and bool(c.get('ai_radar_enabled', False))

    def _ai_radar_schedule():
        c = core.config()
        return (
            int(c.get('ai_radar_interval_sec', 172800) or 172800),
            str(c.get('ai_radar_cron', '') or '').strip(),
            int(c.get('ai_radar_jitter_sec', 120) or 0),
        )

    task_scheduler.SCHEDULER.register(
        'ai_tool_radar',
        ai_radar.generate_once,
        interval_sec=172800,
        jitter_sec=120,
        max_failures=5,
        enabled_fn=_ai_radar_enabled,
        schedule_fn=_ai_radar_schedule,
    )
    return task_scheduler.SCHEDULER


def recover_delivery():
    import send_guard
    with core.db() as c:
        c.execute('BEGIN IMMEDIATE')
        for row in c.execute("SELECT * FROM outbox WHERE status='sending'"):
            send_guard.record_send(row['group_id'], row['content'], 'uncertain', kind=row['kind'],
                                   ref=row['ref'], outbox_id=row['id'], conn=c)
        c.execute("UPDATE outbox SET status='uncertain',error='程序曾在发送途中退出，须人工核对，禁止自动重试' WHERE status='sending'")


def start_scheduler():
    recover_delivery()
    import message_events
    message_events.start()
    register_standalone_jobs().start(poll_sec=10)
    from supervisor import SUPERVISOR
    import transport
    def refresh_memory():
        import group_memory
        if not core.config()['paused']:
            with core.db() as c:
                c.execute('PRAGMA query_only=ON')
                group_memory.refresh(c, core.DATA, int(core.now().timestamp()))

    SUPERVISOR.add('group-memory', refresh_memory, 60, 180)
    SUPERVISOR.add('reports', scheduler_tick, 60, 1200)
    SUPERVISOR.add('delivery', transport.deliver_pending, 5, 180)
