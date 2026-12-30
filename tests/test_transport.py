import core
import transport
import pytest

def test_no_alt_key_usage_in_transport():
    # Avoid collisions with desktop keyboard shortcuts.
    from pathlib import Path
    src = Path(transport.__file__).read_text('utf-8').lower()
    assert "'alt'" not in src and '"alt"' not in src and '0x12' not in src


def test_ocr_requires_one_exact_button(monkeypatch):
    from PIL import Image, ImageGrab
    monkeypatch.setattr(transport, 'foreground', lambda: (42, (10, 20, 1010, 1020)))
    monkeypatch.setattr(ImageGrab, 'grab', lambda **kw: Image.new('RGB', (1000, 1000)))
    box = [(0, 0), (20, 0), (20, 10), (0, 10)]
    button = (box, '发送', .99)
    for candidates in ([], [button, button], [(box, '发送文件', .99)], [(box, '发送', .5)], [button]):
        replies = iter([[(box, '示例群', .99)], candidates])
        monkeypatch.setattr(transport, 'ocr', lambda image: next(replies))
        if candidates == [button]:
            assert transport.check({'name':'示例群'})[-1] == (890, 925)
        else:
            with pytest.raises(transport.NotReady):
                transport.check({'name':'示例群'})


def test_title_exact_and_member_count():
    assert transport.title_matches('示例群(9)','示例群')
    assert not transport.title_matches('示例社区 内部群(9)','示例群')
    assert not transport.title_matches('示例群2(9)','示例群')

@pytest.fixture
def queue(tmp_path,monkeypatch):
    monkeypatch.setattr(core,'DATA',tmp_path);core.init_db()
    core.save_config({'paused':False,'transport':'foreground_ocr'})
    with core.db() as c:
        c.execute("UPDATE groups SET reply_enabled=1")
        c.execute("INSERT INTO outbox(group_id,content,kind,ref,created) VALUES ('demo','test','answer','m',?)",(core.now().isoformat(),))

def test_wrong_window_stays_pending(queue,monkeypatch):
    def blocked(*args): raise transport.NotReady('wrong window')
    monkeypatch.setattr(transport,'send_once',blocked)
    transport.deliver_pending()
    with core.db() as c: assert c.execute('SELECT status FROM outbox').fetchone()[0]=='draft'

def test_uncertain_send_never_retries(queue,monkeypatch):
    calls=[]
    def ambiguous(*args): calls.append(1);raise transport.Uncertain('unknown')
    monkeypatch.setattr(transport,'send_once',ambiguous)
    transport.deliver_pending();transport.deliver_pending()
    assert len(calls)==1
    with core.db() as c: assert c.execute('SELECT status FROM outbox').fetchone()[0]=='uncertain'

def test_pause_blocks_send(queue,monkeypatch):
    core.save_config({'paused':True})
    monkeypatch.setattr(transport,'send_once',lambda *args:pytest.fail('paused'))
    transport.deliver_pending()


def test_verification_preserves_concurrent_incoming(queue,monkeypatch):
    import local_source
    monkeypatch.setattr(transport,'send_once',lambda *a:True)
    monkeypatch.setattr(transport.time,'sleep',lambda *a:None)
    ts=int(core.now().timestamp())
    rows=[dict(id='out',text='test',sender='self',is_self=True,timestamp=ts),
          dict(id='in',text='new question',sender='member',is_self=False,timestamp=ts)]
    monkeypatch.setattr(local_source,'read_group',lambda *a:dict(rows=rows))
    transport.deliver_pending()
    with core.db() as c:
        assert c.execute('SELECT status FROM outbox').fetchone()[0]=='sent'
        assert c.execute("SELECT count(*) FROM incoming_jobs j JOIN messages m ON m.id=j.message_id WHERE m.text='new question'").fetchone()[0]==1
