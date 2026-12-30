from types import SimpleNamespace
import time
import core
import message_events as events


def test_wal_events_only():
    events.CHANGED.clear()
    h = events.Handler()
    h.on_any_event(SimpleNamespace(is_directory=False,event_type='modified',src_path='message_0.db-wal'))
    assert events.CHANGED.is_set()
    events.CHANGED.clear()
    for path in ['contact.db','message_0.db-shm','message_0.db.backup','unrelated.txt']:
        h.on_any_event(SimpleNamespace(is_directory=False,event_type='modified',src_path=path))
    assert not events.CHANGED.is_set()


def test_durable_queue_deduplicates(tmp_path,monkeypatch):
    monkeypatch.setattr(core,'DATA',tmp_path)
    core.init_db()
    mid=core.ingest('demo',[dict(id='x',text='question',sender='test',timestamp=core.now().isoformat())])[0]
    events.enqueue(mid);events.enqueue(mid)
    with core.db() as c:
        assert c.execute('SELECT count(*) FROM incoming_jobs').fetchone()[0]==1
        assert c.execute('SELECT state FROM incoming_jobs').fetchone()[0]=='queued'


def test_sync_queues_without_model(tmp_path,monkeypatch):
    import connectors
    import local_source
    monkeypatch.setattr(core,'DATA',tmp_path)
    core.init_db()
    with core.db() as c: c.execute('UPDATE groups SET live_after=1,reply_enabled=1')
    monkeypatch.setattr(local_source,'available',lambda:True)
    monkeypatch.setattr(local_source,'read_group',lambda g:dict(remote_id='g@chatroom',bot_id='self',total=1,skipped=0,
        rows=[dict(id='x',text='question',sender='test',timestamp=core.now().isoformat(),mentions=['self'])]))
    monkeypatch.setattr(core,'answer',lambda *a: (_ for _ in ()).throw(AssertionError('sync must not call model')))
    connectors.sync_group('demo',quiet=True)
    connectors.sync_group('demo',quiet=True)
    with core.db() as c:
        assert c.execute('SELECT count(*) FROM incoming_jobs').fetchone()[0]==1


def test_native_directory_notification(tmp_path):
    from watchdog.observers import Observer
    events.CHANGED.clear()
    observer=Observer()
    observer.schedule(events.Handler(),str(tmp_path),recursive=False)
    observer.start()
    try:
        (tmp_path/'message_0.db-wal').write_bytes(b'test notification only')
        assert events.CHANGED.wait(5), 'OS notification was not delivered'
    finally:
        observer.stop();observer.join(2)
        events.CHANGED.clear()


def test_bad_group_does_not_block_other_groups(tmp_path,monkeypatch):
    import connectors
    import pytest
    monkeypatch.setattr(core,'DATA',tmp_path)
    core.init_db();core.save_config({'paused':False,'sync_enabled':True})
    with core.db() as c:c.execute("INSERT INTO groups(id,name) VALUES ('second','second')")
    calls=[]
    def sync(gid,**kw):
        calls.append(gid)
        if gid=='demo':raise ValueError('first group unavailable')
    monkeypatch.setattr(connectors,'sync_group',sync)
    with pytest.raises(ValueError):events.reconcile()
    assert calls==['demo','second']


def test_reconcile_auto_disables_unused_demo_when_real_group_bound(tmp_path, monkeypatch):
    import connectors
    monkeypatch.setattr(core, 'DATA', tmp_path)
    core.init_db()
    core.save_config({'paused': False, 'sync_enabled': True})
    with core.db() as c:
        c.execute("UPDATE groups SET sync_error='本机联系人中未唯一匹配该群' WHERE id='demo'")
        c.execute("INSERT INTO groups(id,name,remote_id,enabled) VALUES ('demo-bound','示例测试群','demo-bound@chatroom',1)")
    calls = []
    monkeypatch.setattr(connectors, 'sync_group', lambda gid, **kw: calls.append(gid))
    monkeypatch.setattr(events.CHANGED, 'wait', lambda seconds: False)
    assert events.Listener()() is None
    assert calls == ['demo-bound']
    with core.db() as c:
        row = c.execute("SELECT enabled, sync_error FROM groups WHERE id='demo'").fetchone()
        assert row['enabled'] == 0 and row['sync_error'] is None


def test_reconcile_keeps_demo_when_bound_or_has_messages(tmp_path, monkeypatch):
    import connectors
    monkeypatch.setattr(core, 'DATA', tmp_path)
    core.init_db()
    core.save_config({'paused': False, 'sync_enabled': True})
    with core.db() as c:
        c.execute("INSERT INTO groups(id,name,remote_id,enabled) VALUES ('demo-bound','示例测试群','demo-bound@chatroom',1)")
    core.ingest('demo', [dict(id='m1', text='已导入历史消息', sender='测试', timestamp=core.now().isoformat())])
    calls = []
    monkeypatch.setattr(connectors, 'sync_group', lambda gid, **kw: calls.append(gid))
    events.reconcile()
    assert calls == ['demo', 'demo-bound']
    with core.db() as c:
        assert c.execute("SELECT enabled FROM groups WHERE id='demo'").fetchone()['enabled'] == 1


def test_snapshot_retries_transient_source_change(tmp_path, monkeypatch):
    import sqlite3
    import pytest
    import local_source
    monkeypatch.setattr(core, 'DATA', tmp_path)
    (tmp_path / 'wechat-key.dpapi').write_bytes(b'dummy')
    monkeypatch.setattr(local_source, 'crypt', lambda raw, dec: b'0' * 64)
    monkeypatch.setattr(local_source.time, 'sleep', lambda sec: None)
    attempts = []

    class FlakyDecryptor:
        def __init__(self, key):
            self.last_result = {}

        def decrypt_database(self, src, out):
            attempts.append(1)
            if len(attempts) == 1:
                self.last_result = {'source_changed_during_read': True}
                return False
            self.last_result = {'source_changed_during_read': False}
            conn = sqlite3.connect(out)
            conn.execute('CREATE TABLE t(x INT)')
            conn.execute('INSERT INTO t VALUES (42)')
            conn.commit()
            conn.close()
            return True

    monkeypatch.setattr(local_source, 'WeChatDatabaseDecryptor', FlakyDecryptor)
    src = tmp_path / 'message_0.db'
    src.write_bytes(b'placeholder')
    with local_source.snapshot(src, retries=2, retry_delay=0) as conn:
        assert conn.execute('SELECT x FROM t').fetchone()[0] == 42
    assert len(attempts) == 2

    class AlwaysChangingDecryptor:
        def __init__(self, key):
            self.last_result = {}

        def decrypt_database(self, src, out):
            self.last_result = {'source_changed_during_read': True}
            return False

    monkeypatch.setattr(local_source, 'WeChatDatabaseDecryptor', AlwaysChangingDecryptor)
    with pytest.raises(ValueError, match='读取时微信数据库发生变化'):
        with local_source.snapshot(src, retries=1, retry_delay=0):
            pass
