import json
import secrets
import threading
import uuid
from urllib.parse import urlparse
from flask import Flask, jsonify, request, render_template, abort
import core
import connectors

app=Flask(__name__)
app.config['MAX_CONTENT_LENGTH']=20*1024*1024
TOKEN=secrets.token_urlsafe(32)
TASKS={}
TASK_LOCK=threading.Lock()
AI_LOCK=threading.Lock()
core.init_db()
connectors.register_standalone_jobs()

@app.before_request
def local_only():
    if request.host not in ('127.0.0.1:8765','localhost:8765'): abort(403)
    if request.path.startswith('/api/') and request.path != '/api/health' and request.headers.get('X-Local-Token')!=TOKEN: abort(403)
    origin=request.headers.get('Origin')
    if origin and origin not in ('http://127.0.0.1:8765','http://localhost:8765'): abort(403)

@app.after_request
def headers(resp):
    resp.headers['Cache-Control']='no-store'
    resp.headers['X-Content-Type-Options']='nosniff'
    resp.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    return resp

@app.errorhandler(ValueError)
def bad_input(e): return jsonify(error=str(e)),400

@app.errorhandler(Exception)
def unexpected(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e,HTTPException): return jsonify(error=e.description),e.code
    core.event('操作失败：'+type(e).__name__,'error')
    return jsonify(error='操作失败，请检查输入格式或连接状态（'+type(e).__name__+'）'),500

@app.get('/api/health')
def health():
    from supervisor import SUPERVISOR, wechat_running
    snapshot = SUPERVISOR.snapshot()
    expected = {'answer-0', 'answer-1', 'message-events', 'delivery', 'group-memory', 'reports', 'standalone-scheduler'}
    if not expected.issubset(snapshot['threads']):
        snapshot.update(healthy=False, degraded=True)
    return jsonify(**snapshot, wechat_running=wechat_running())

@app.get('/')
def index(): return render_template('index.html',token=TOKEN)

def task(fn,*args):
    with TASK_LOCK:
        if any(v['status']=='running' for v in TASKS.values()):
            raise ValueError('已有后台任务，请等待完成后再操作')
        while len(TASKS)>=100:
            TASKS.pop(next(iter(TASKS)))
        tid=uuid.uuid4().hex
        TASKS[tid]=dict(status='running')
    def run():
        try:
            with AI_LOCK: result=fn(*args)
            with TASK_LOCK: TASKS[tid]=dict(status='done',result=result)
        except Exception as e:
            with TASK_LOCK: TASKS[tid]=dict(status='failed',error=str(e) if isinstance(e,ValueError) else type(e).__name__)
    threading.Thread(target=run,daemon=True).start()
    return jsonify(task_id=tid)

@app.get('/api/tasks/<tid>')
def task_status(tid):
    with TASK_LOCK: return jsonify(TASKS.get(tid,dict(status='failed',error='任务不存在或服务已重启')))

@app.get('/api/state')
def state():
    with core.db() as c:
        groups=[dict(x) for x in c.execute('''SELECT g.*,count(m.id) AS message_count,min(m.ts) AS first_ts,max(m.ts) AS last_ts
          FROM groups g LEFT JOIN messages m ON m.group_id=g.id GROUP BY g.id''')]
        reports=[dict(x) for x in c.execute('SELECT r.*,g.name FROM reports r JOIN groups g ON g.id=r.group_id ORDER BY created DESC LIMIT 50')]
        warmups=[dict(x, content_hash=core.content_hash(x['content'])) for x in c.execute('SELECT w.*,g.name FROM warmup_logs w JOIN groups g ON g.id=w.group_id ORDER BY created DESC LIMIT 20')]
        outbox=[dict(x) for x in c.execute('SELECT o.*,g.name FROM outbox o JOIN groups g ON g.id=o.group_id ORDER BY o.id DESC LIMIT 50')]
        events=[dict(x) for x in c.execute('SELECT * FROM events ORDER BY id DESC LIMIT 25')]
    import local_source
    import message_events
    import knowledge_base
    import send_guard
    import codex_watch
    import knowledge_distill
    import ai_radar
    import task_scheduler
    cfg=core.config()
    ready=False
    detail='发送已关闭；入站监听与答疑草稿独立运行。'
    if cfg['transport']=='background_native':
        import background_transport
        try:
            bridge=background_transport.status()
            ready=bridge.get('compatible',False)
            detail='后台发送模块已连接（'+bridge.get('version','未知版本')+'）。请保持微信已登录；发送不使用鼠标、键盘或聊天窗口，按稳定群 ID 投递并查原群记录核验。' if ready else '后台模块与当前客户端版本不匹配，发送已阻止。'
        except Exception:
            detail='后台发送模块未连接。请通过“启动后台微信.cmd”打开兼容客户端并登录；不会自动退回前台操作。'
    elif cfg['transport']=='foreground_ocr':
        ready=True
        detail='前台 OCR 专机模式（带 3–7 秒拟人延迟）：保持目标微信群在前台、输入框为空、键鼠空闲即可自动发送。'
    return jsonify(config=core.config(),key_saved=(core.DATA/'api-key.dpapi').exists(),local_source_ready=local_source.available(),
        kb=knowledge_base.status(),groups=groups,reports=reports,warmups=warmups,
        listener=dict(message_events.STATUS),outbox=outbox,events=events,transport=dict(ready=ready,detail=detail),
        send_guard=send_guard.summary(limit=20),
        codex_watch=dict(events=codex_watch.recent_events(limit=20),job=task_scheduler.SCHEDULER.status('codex_reset_watch')),
        kb_auto=dict(**knowledge_distill.status(),job=task_scheduler.SCHEDULER.status('kb_auto_distill')),
        ai_radar=dict(briefs=ai_radar.recent_briefs(limit=12),job=task_scheduler.SCHEDULER.status('ai_tool_radar')),
        scheduler_jobs=task_scheduler.SCHEDULER.status())

@app.post('/api/config')
def save_config():
    d=request.get_json(silent=True)
    if not isinstance(d,dict): raise ValueError('请求体必须是 JSON 对象')
    d=dict(d)
    cur_cfg=core.config()
    url=d.get('base_url',cur_cfg['base_url'])
    if not isinstance(url,str): raise ValueError('模型地址格式无效')
    p=urlparse(url)
    if p.scheme!='https' and p.hostname not in ('127.0.0.1','localhost'): raise ValueError('模型地址必须使用 HTTPS')
    if p.username or p.password: raise ValueError('地址中不能嵌入凭据')
    if 'transport' in d and d['transport'] not in ('disabled','foreground_ocr','background_native'): raise ValueError('不支持的发送通道')
    for tk in ('weekly_time','daily_time'):
        if tk in d:
            if not isinstance(d[tk],str): raise ValueError('时间应为 HH:MM')
            from datetime import datetime
            try: d[tk]=datetime.strptime(d[tk].strip(),'%H:%M').strftime('%H:%M')
            except ValueError: raise ValueError('时间应为 HH:MM')
    def _int_field(key, lo, hi, label):
        val=d[key]
        if isinstance(val,bool) or not isinstance(val,int):
            if isinstance(val,str) and val.strip().isdigit(): val=int(val.strip())
            else: raise ValueError(label)
        if not (lo<=val<=hi): raise ValueError(label)
        d[key]=val
    if 'weekly_day' in d: _int_field('weekly_day',0,6,'星期无效')
    if 'warmup_idle_hours' in d: _int_field('warmup_idle_hours',1,48,'冷场小时数应在 1–48 之间')
    if 'warmup_start_hour' in d: _int_field('warmup_start_hour',0,23,'暖群开始小时应在 0–23 之间')
    if 'warmup_end_hour' in d: _int_field('warmup_end_hour',1,24,'暖群结束小时应在 1–24 之间')
    if 'send_global_hourly_limit' in d: _int_field('send_global_hourly_limit',0,500,'全局每小时限流应在 0–500 之间')
    if 'send_group_hourly_limit' in d: _int_field('send_group_hourly_limit',0,200,'单群每小时限流应在 0–200 之间')
    if 'send_dedup_window_sec' in d: _int_field('send_dedup_window_sec',0,86400,'去重时间窗应在 0–86400 秒之间')
    if 'codex_watch_interval_sec' in d: _int_field('codex_watch_interval_sec',60,86400,'Codex 监测间隔应在 60–86400 秒之间')
    if 'codex_watch_jitter_sec' in d: _int_field('codex_watch_jitter_sec',0,120,'随机抖动应在 0–120 秒之间')
    if 'codex_watch_probe_jump_pct' in d: _int_field('codex_watch_probe_jump_pct',10,100,'额度突增阈值应在 10–100 之间')
    if 'kb_auto_interval_sec' in d: _int_field('kb_auto_interval_sec',300,604800,'知识库沉淀周期应在 300–604800 秒之间')
    if 'kb_auto_min_messages' in d: _int_field('kb_auto_min_messages',1,500,'知识库沉淀最少消息数应在 1–500 之间')
    if 'ai_radar_interval_sec' in d: _int_field('ai_radar_interval_sec',3600,604800,'AI 新工具短报周期应在 3600–604800 秒之间')
    if 'ai_radar_jitter_sec' in d: _int_field('ai_radar_jitter_sec',0,600,'AI 新工具短报抖动应在 0–600 秒之间')
    if 'ai_radar_max_items' in d: _int_field('ai_radar_max_items',3,5,'AI 新工具短报条数应在 3–5 之间')
    if 'send_dedup_similarity' in d:
        val=d['send_dedup_similarity']
        if isinstance(val,bool): raise ValueError('去重相似度阈值应在 0.5–1.0 之间')
        try: val=float(val)
        except (TypeError,ValueError): raise ValueError('去重相似度阈值应在 0.5–1.0 之间')
        if not (0.5<=val<=1.0): raise ValueError('去重相似度阈值应在 0.5–1.0 之间')
        d['send_dedup_similarity']=round(val,3)
    s_hr=d.get('warmup_start_hour',cur_cfg.get('warmup_start_hour',10))
    e_hr=d.get('warmup_end_hour',cur_cfg.get('warmup_end_hour',22))
    if s_hr>=e_hr: raise ValueError('暖群时间段不合法（开始小时须小于结束小时）')
    if 'kb_dir' in d:
        if not isinstance(d['kb_dir'],str): raise ValueError('知识库目录必须是字符串')
        kb_val=d['kb_dir'].strip()
        if kb_val:
            from pathlib import Path
            if '..' in Path(kb_val).parts or not Path(kb_val).is_dir():
                raise ValueError('知识库目录不存在或包含非法路径')
        d['kb_dir']=kb_val
    if 'kb_auto_dir' in d:
        if not isinstance(d['kb_auto_dir'],str): raise ValueError('本地自动沉淀知识库目录必须是字符串')
        ka_val=d['kb_auto_dir'].strip()
        if ka_val:
            from pathlib import Path
            if '..' in Path(ka_val).parts:
                raise ValueError('本地自动沉淀知识库目录包含非法路径')
        d['kb_auto_dir']=ka_val
    if 'ai_radar_cron' in d:
        if not isinstance(d['ai_radar_cron'],str): raise ValueError('AI 新工具短报 Cron 表达式必须是字符串')
        rcron=d['ai_radar_cron'].strip()
        if rcron:
            import task_scheduler
            task_scheduler.parse_cron(rcron)
        d['ai_radar_cron']=rcron
    if 'ai_radar_queries' in d:
        import ai_radar
        d['ai_radar_queries']=ai_radar.parse_list(d['ai_radar_queries'])[:4]
    if 'ai_radar_group_ids' in d:
        import ai_radar
        d['ai_radar_group_ids']=ai_radar.parse_list(d['ai_radar_group_ids'])
    if 'codex_watch_cron' in d:
        if not isinstance(d['codex_watch_cron'],str): raise ValueError('Cron 表达式必须是字符串')
        cron_val=d['codex_watch_cron'].strip()
        if cron_val:
            import task_scheduler
            task_scheduler.parse_cron(cron_val)
        d['codex_watch_cron']=cron_val
    if 'codex_watch_status_url' in d:
        if not isinstance(d['codex_watch_status_url'],str): raise ValueError('状态页地址必须是字符串')
        su=d['codex_watch_status_url'].strip()
        if su:
            sp=urlparse(su)
            if sp.username or sp.password or (sp.scheme!='https' and sp.hostname not in ('127.0.0.1','localhost')):
                raise ValueError('状态页地址必须使用 HTTPS 且不能含凭据')
        d['codex_watch_status_url']=su
    if 'codex_watch_feed_urls' in d:
        import codex_watch
        feeds=codex_watch.parse_url_list(d['codex_watch_feed_urls'])
        for fu in feeds:
            fp=urlparse(fu)
            if fp.username or fp.password or (fp.scheme!='https' and fp.hostname not in ('127.0.0.1','localhost')):
                raise ValueError(f'公告/RSS 地址无效（须为 HTTPS）：{fu}')
        d['codex_watch_feed_urls']=feeds
    if 'codex_watch_probe_cmd' in d:
        if not isinstance(d['codex_watch_probe_cmd'],str) or len(d['codex_watch_probe_cmd'])>500:
            raise ValueError('本地探针命令须为 500 字以内字符串')
        d['codex_watch_probe_cmd']=d['codex_watch_probe_cmd'].strip()
    if 'codex_watch_group_ids' in d:
        import codex_watch
        d['codex_watch_group_ids']=codex_watch.parse_url_list(d['codex_watch_group_ids'])
    if 'admin_sender_ids' in d:
        import send_guard
        d['admin_sender_ids']=send_guard.parse_sender_id_list(d['admin_sender_ids'])
    for k in ('paused','sync_enabled','web_enabled','daily_enabled','daily_send','warmup_enabled','warmup_send','codex_watch_enabled','codex_watch_auto_send','kb_auto_enabled','ai_radar_enabled','ai_radar_auto_send'):
        if k in d and not isinstance(d[k],bool): raise ValueError('开关必须为布尔值')
    # Changing provider requires entering that provider's key, preventing accidental credential forwarding.
    if url.rstrip('/')!=cur_cfg['base_url'].rstrip('/') and not d.get('api_key'): raise ValueError('更换服务地址时请同时填写对应密钥')
    new_key=d.get('api_key') if isinstance(d.get('api_key'),str) and d.get('api_key').strip() else None
    core.save_config(d, new_api_key=new_key)
    return jsonify(ok=True)

@app.get('/api/models')
def model_list(): return jsonify(models=core.models())

@app.post('/api/test-model')
def test_model(): return task(core.llm,'你是连接测试助手。','请只回复：连接成功。',64)

@app.post('/api/groups')
def save_group():
    d=request.get_json(silent=True)
    if not isinstance(d,dict): raise ValueError('请求体必须是 JSON 对象')
    name=str(d.get('name','')).strip()
    if not name or len(name)>120: raise ValueError('请填写有效群名')
    gid=d.get('id') or uuid.uuid4().hex
    remote_id=str(d.get('remote_id','')).strip()
    if d.get('weekly_send'): raise ValueError('周报必须先预览；发送通道接通前不能启用定时发群')
    agg_sec=None
    if 'aggregate_window_sec' in d:
        val=d['aggregate_window_sec']
        if isinstance(val,bool) or not isinstance(val,int):
            if isinstance(val,str) and val.strip().isdigit(): val=int(val.strip())
            else: raise ValueError('@ 聚合窗口秒数应在 0–120 之间')
        if not (0<=val<=120): raise ValueError('@ 聚合窗口秒数应在 0–120 之间')
        agg_sec=val
    with core.db() as c:
        if remote_id:
            dup=c.execute('SELECT id,name FROM groups WHERE remote_id=? AND id!=?',(remote_id,gid)).fetchone()
            if dup: raise ValueError(f'稳定群 ID 已被「{dup["name"]}」绑定，禁止重复绑定同一群')
        old=c.execute('SELECT * FROM groups WHERE id=?',(gid,)).fetchone()
        if old and old['remote_id'] and old['remote_id'] != remote_id and c.execute(
                'SELECT 1 FROM messages WHERE group_id=? LIMIT 1', (gid,)).fetchone():
            raise ValueError('该群已有历史记录，换群请新建独立群配置')
        live_after=old['live_after'] if old and old['reply_enabled'] else int(core.now().timestamp())
        if agg_sec is None:
            agg_sec=int(old['aggregate_window_sec'] or 0) if old and 'aggregate_window_sec' in old.keys() else 0
        c.execute('''INSERT INTO groups(id,name,remote_id,enabled,reply_enabled,live_after,aggregate_window_sec) VALUES (?,?,?,?,?,?,?)
          ON CONFLICT(id) DO UPDATE SET name=excluded.name,remote_id=excluded.remote_id,
          enabled=excluded.enabled,reply_enabled=excluded.reply_enabled,live_after=excluded.live_after,
          aggregate_window_sec=excluded.aggregate_window_sec''',
          (gid,name,remote_id,int(bool(d.get('enabled',True))),int(bool(d.get('reply_enabled',False))),live_after,agg_sec))
        if old and (old['remote_id']!=remote_id or old['name']!=name):
            c.execute("UPDATE outbox SET status='cancelled',error='群绑定信息已变更，旧待发草稿已自动撤销' WHERE group_id=? AND status='draft'",(gid,))
    return jsonify(id=gid)

@app.post('/api/discover')
def discover(): return task(connectors.discover)

@app.post('/api/sync')
def sync():
    d=request.get_json(); return task(connectors.sync_group,d['group_id'],bool(d.get('full',False)))

@app.post('/api/import')
def import_messages():
    gid=request.form['group_id']
    upload=request.files['file']
    raw=json.loads(upload.read().decode('utf-8-sig'))
    rows=raw if isinstance(raw,list) else raw.get('messages',[])
    if not isinstance(rows,list): raise ValueError('JSON 必须是消息数组或含 messages 数组的对象')
    if rows and 'createTime' in rows[0]: rows=[x for m in rows if (x:=connectors.normalize(m))]
    count=len(core.ingest(gid,rows))
    core.event(f'导入 {count} 条消息；历史导入不会触发自动回复')
    return jsonify(added=count)

@app.post('/api/ask')
def ask():
    d=request.get_json(); q=str(d.get('question','')).strip()
    if not q or len(q)>2000: raise ValueError('问题长度应为 1–2000 字')
    return task(core.answer,d['group_id'],q)

@app.post('/api/report')
def report():
    d=request.get_json()
    a=core.timestamp(d['start']); b=core.timestamp(d['end'])+86400
    if b<=a: raise ValueError('结束日期不能早于开始日期')
    return task(core.report,d['group_id'],a,b)

@app.post('/api/daily-report')
def daily_report_api():
    d=request.get_json(silent=True)
    if not isinstance(d,dict) or not d.get('group_id'): raise ValueError('请指定目标群')
    day_str=str(d.get('day') or '').strip() or None
    if day_str:
        from datetime import datetime
        try: day_str=datetime.strptime(day_str,'%Y-%m-%d').strftime('%Y-%m-%d')
        except ValueError: raise ValueError('日期格式应为 YYYY-MM-DD')
    return task(core.daily_report,d['group_id'],day_str)

@app.post('/api/warmup')
def warmup_api():
    d=request.get_json(silent=True)
    if not isinstance(d,dict) or not d.get('group_id'): raise ValueError('请指定目标群')
    return task(core.generate_warmup,d['group_id'],True)

@app.post('/api/warmup/queue')
def warmup_queue_api():
    d=request.get_json(silent=True)
    if not isinstance(d,dict): raise ValueError('请求体必须是 JSON 对象')
    wid=str(d.get('warmup_id','')).strip()
    expected_hash=str(d.get('content_hash','')).strip()
    today=core.now().strftime('%Y-%m-%d')
    with core.db() as c:
        w=c.execute('SELECT w.*,g.enabled,g.reply_enabled FROM warmup_logs w JOIN groups g ON g.id=w.group_id WHERE w.id=?',(wid,)).fetchone()
        if not w: raise ValueError('暖群记录不存在')
        if not (w['enabled'] and w['reply_enabled']): raise ValueError('目标群未启用或未开启响应，禁止入队发群')
        if w['day_key']!=today: raise ValueError('该暖群预览已过期（非当日），请重新生成今日暖群')
        if w['status']!='preview': raise ValueError('今日暖群已入队，禁止重复入队')
        actual_hash=core.content_hash(w['content'])
        if not expected_hash or expected_hash!=actual_hash:
            raise ValueError('暖群内容已更新，请刷新页面重新核对后再确认')
        text=(w['content'] or '').strip()
        if not text or len(text)>1750: raise ValueError('暖群正文长度不合法')
        ref='warmup:'+w['group_id']+':'+w['day_key']
        existing_out=c.execute('SELECT id,status FROM outbox WHERE ref=?',(ref,)).fetchone()
        if existing_out and existing_out['status'] in ('draft','sending','sent','uncertain'):
            raise ValueError('今日暖群已在发送队列中，禁止重复入队')
        c.execute('INSERT INTO outbox(group_id,content,kind,ref,created) VALUES (?,?,?,?,?) ON CONFLICT(ref) DO UPDATE SET content=excluded.content,kind=excluded.kind,status=\'draft\',error=NULL,created=excluded.created',
                  (w['group_id'],text,'warmup_manual',ref,core.now().isoformat()))
        c.execute("UPDATE warmup_logs SET status='queued' WHERE id=?",(wid,))
    core.event('暖群内容已人工确认并进入发送队列')
    return jsonify(ok=True)

@app.post('/api/codex-watch/check')
def codex_watch_check_api():
    import codex_watch
    return task(codex_watch.check_once)

@app.post('/api/codex-watch/queue')
def codex_watch_queue_api():
    import codex_watch
    d=request.get_json(silent=True)
    if not isinstance(d,dict) or not d.get('event_id'): raise ValueError('请指定要入队的监测事件 ID')
    queued=codex_watch.queue_event_manually(str(d['event_id']),d.get('group_ids'))
    return jsonify(ok=True,queued=queued)

@app.post('/api/kb-auto/run')
def kb_auto_run_api():
    import knowledge_distill
    d=request.get_json(silent=True) or {}
    gid=str(d.get('group_id') or '').strip() if isinstance(d,dict) else ''
    force=bool(d.get('force',False)) if isinstance(d,dict) else False
    if gid:
        return task(knowledge_distill.distill_group,gid,force)
    return task(knowledge_distill.distill_all,force)

@app.post('/api/ai-radar/preview')
def ai_radar_preview_api():
    import ai_radar
    return task(ai_radar.preview)

@app.post('/api/ai-radar/queue')
def ai_radar_queue_api():
    import ai_radar
    d=request.get_json(silent=True)
    if not isinstance(d,dict) or not d.get('brief_id'): raise ValueError('请指定要入队的 AI 短报 ID')
    queued=ai_radar.queue_brief_manually(str(d['brief_id']),d.get('group_ids'))
    return jsonify(ok=True,queued=queued)

@app.post('/api/scheduler/reset')
def scheduler_reset_api():
    import task_scheduler
    d=request.get_json(silent=True)
    if not isinstance(d,dict) or not d.get('name'): raise ValueError('请指定要重置的定时任务名称')
    job=task_scheduler.SCHEDULER.reset_circuit(str(d['name']).strip())
    return jsonify(ok=True,job=job)

def server_log(path, max_bytes=5 * 1024 * 1024):
    import logging
    from logging.handlers import RotatingFileHandler
    handler = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=3, encoding='utf-8', delay=True)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
    return handler


if __name__=='__main__':
    # Claim the loopback port before recovering any queues or starting senders.
    from werkzeug.serving import make_server
    with make_server('127.0.0.1', 8765, app, threaded=True) as server:
        import logging
        logging.basicConfig(level=logging.WARNING, handlers=[server_log(core.DATA / 'server.log')], force=True)
        connectors.start_scheduler()
        server.serve_forever()
