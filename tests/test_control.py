"""端末の操作。メッセージの検証、scrcpy 3.x のバイト列、回転への追従、秘密の値の消去と、口の認証・排他。"""

import asyncio
import struct
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from android_av_stream import app, control
from android_av_stream.control import (
    Control,
    ControlError,
    encode_keycode,
    encode_scroll,
    encode_set_clipboard,
    encode_text,
    encode_touch,
    parse_control_message,
    parse_display_size,
)
from android_av_stream.scrcpy import DeviceNotFound

URL = "/api/ws/control/emulator-5554"


def test_touch_layout_matches_scrcpy3():
    b = encode_touch("down", 10, 20, 1280, 800)
    assert len(b) == 32
    t, action, pid, x, y, w, h, pressure, _abtn, btns = struct.unpack(">BBqiiHHHII", b)
    assert (t, action, pid, x, y, w, h, pressure, btns) == (2, 0, -2, 10, 20, 1280, 800, 0xFFFF, 1)
    assert struct.unpack(">BBqiiHHHII", encode_touch("up", 1, 1, 2, 2))[7] == 0


def test_other_layouts():
    assert len(encode_scroll(1, 2, 3, 4, -1.0)) == 21
    # 1 ノッチ = 0x7FFF/16(サーバ側で 16 倍される)。16 ノッチで上限
    assert struct.unpack(">BiiHHhhi", encode_scroll(1, 2, 3, 4, 1.0))[6] == 0x7FFF // 16
    assert struct.unpack(">BiiHHhhi", encode_scroll(1, 2, 3, 4, -99))[6] == -0x7FFF
    assert encode_keycode(0, 66) == struct.pack(">BBiii", 0, 0, 66, 0, 0)
    assert encode_text("ab") == b"\x01\x00\x00\x00\x02ab"
    clip = encode_set_clipboard("日", paste=True)
    assert clip[0] == 9 and clip[9] == 1 and clip[14:] == "日".encode()


def test_display_size_from_dumpsys():
    assert parse_display_size("  init=2560x1600 420dpi cur=1600x2560 app=1600x2464") == (1600, 2560)
    # 仮想ディスプレイが先に並んでも主ディスプレイ(mDisplayId=0)を使う(実機の出力の形)
    two = ("Display: mDisplayId=17\n    init=1080x672 1dpi cur=1080x672 app=1080x672\n"
           "Display: mDisplayId=0 (organized)\n    init=2560x1600 320dpi cur=2560x1600 app=2560x1600\n")
    assert parse_display_size(two) == (2560, 1600)
    with pytest.raises(RuntimeError):
        parse_display_size("no size here")


@pytest.mark.parametrize("msg", [{"type": "text", "text": ""}, {"type": "key", "key": "F1"}, {"type": "pointer", "action": "down", "x": -0.1, "y": 0}])
def test_invalid_messages(msg):
    with pytest.raises(ControlError):
        parse_control_message(msg)


class _FakeWriter:
    def __init__(self, fail_after=None):
        self.sent, self.fail_after, self.closed = [], fail_after, False

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True

    def write(self, data):
        self.sent.append(data)

    async def drain(self):
        if self.fail_after is not None and len(self.sent) > self.fail_after:
            raise OSError("broken pipe")


async def test_clipboard_is_cleared_even_when_paste_is_cancelled():
    ctl = Control("dummy")
    ctl._source.writer, ctl._size = _FakeWriter(), (100, 100)
    task = asyncio.create_task(ctl.handle({"type": "text", "text": "秘密"}))
    await asyncio.sleep(0.05)  # 貼り付けを送って待っている最中に
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert ctl._source.writer.sent[-1] == encode_set_clipboard("", paste=False)
    assert ctl._clipboard_dirty is False


def _offline_client(dumpsys="Display: mDisplayId=0\n  cur=1000x2000\n"):
    ctl = Control("dummy")
    ctl._source.writer, ctl._size = _FakeWriter(), (100, 100)
    calls = []

    async def fake_adb(*args):
        calls.append(args)
        return dumpsys if "dumpsys" in args else ""

    ctl._adb = fake_adb
    return ctl, calls


async def test_pointer_down_rereads_display_size_and_scales():
    ctl, calls = _offline_client()
    assert (await ctl.handle({"type": "pointer", "action": "down", "x": 0.5, "y": 1.0, "seq": 3})) == {"type": "ack", "seq": 3, "ok": True}
    # 先に今のサイズで送り(dumpsys を待たない)、裏で取り直してサイズが変わっていたので新しいサイズで送り直す
    await ctl._refresh_task
    assert ctl._source.writer.sent == [encode_touch("down", 50, 99, 100, 100), encode_touch("down", 500, 1999, 1000, 2000)]
    await ctl.handle({"type": "pointer", "action": "move", "x": 0.1, "y": 0.1})
    assert sum("dumpsys" in c for c in calls) == 1  # move では取り直さない
    await ctl.handle({"type": "pointer", "action": "down", "x": 0.5, "y": 0.5})
    await ctl._refresh_task
    assert ctl._source.writer.sent[-1] == encode_touch("down", 500, 1000, 1000, 2000)  # サイズが同じなら送り直さない
    assert ctl._source.writer.sent[-2] == encode_touch("move", 100, 200, 1000, 2000)


async def test_finished_gesture_during_size_refresh_is_not_replayed():
    ctl, _ = _offline_client()
    gate = asyncio.Event()
    adb = ctl._adb

    async def slow_adb(*args):
        await gate.wait()  # dumpsys が遅い間に up まで届く
        return await adb(*args)

    ctl._adb = slow_adb
    await ctl.handle({"type": "pointer", "action": "down", "x": 0.5, "y": 0.5})
    await ctl.handle({"type": "pointer", "action": "move", "x": 0.5, "y": 0.2})
    await ctl.handle({"type": "pointer", "action": "up", "x": 0.5, "y": 0.1})  # dumpsys を待たずに送れる
    assert len(ctl._source.writer.sent) == 3
    gate.set()
    await ctl._refresh_task
    # 離し終えたジェスチャーは送り直さない(そのタップで回転した場合に二重タップになる)
    assert len(ctl._source.writer.sent) == 3 and ctl._size == (1000, 2000)


async def test_invalid_message_returns_error_without_sending():
    ctl, _ = _offline_client()
    r = await ctl.handle({"type": "key", "key": "F1", "seq": 9})
    assert r["type"] == "error" and r["seq"] == 9 and ctl._source.writer.sent == []


async def test_stop_clears_clipboard_left_dirty():
    ctl, _ = _offline_client()
    ctl._clipboard_dirty = True  # 貼り付け後に消せなかった状態
    writer = ctl._source.writer
    writer.close = lambda: None

    async def wait_closed():
        pass

    writer.wait_closed = wait_closed
    await ctl.stop()
    assert writer.sent[-1] == encode_set_clipboard("", paste=False)
    assert ctl._clipboard_dirty is False


async def test_size_refresh_failure_keeps_last_size():
    ctl, _ = _offline_client(dumpsys="garbage")
    r = await ctl.handle({"type": "pointer", "action": "down", "x": 0.5, "y": 0.5})
    await ctl._refresh_task
    assert r["ok"] and ctl._source.writer.sent == [encode_touch("down", 50, 50, 100, 100)]


async def test_stop_releases_held_touch_and_tolerates_dead_server():
    ctl, _ = _offline_client()
    await ctl.handle({"type": "pointer", "action": "move", "x": 0.2, "y": 0.3})
    writer = ctl._source.writer
    writer.close = lambda: None

    async def wait_closed():
        pass

    writer.wait_closed = wait_closed

    class _Dead:
        returncode = 1

        async def wait(self):
            pass

        def terminate(self):
            raise ProcessLookupError

        kill = terminate

    ctl._source._process = _Dead()
    ctl._source._log_task = asyncio.create_task(asyncio.sleep(0))
    await ctl.stop()  # 終わったプロセスでも例外にしない
    assert writer.sent[-1] == encode_touch("up", 20, 30, 100, 100)


async def test_only_the_held_gesture_is_replayed_after_size_change():
    ctl, _ = _offline_client()
    gate = asyncio.Event()
    adb = ctl._adb

    async def slow_adb(*args):
        await gate.wait()
        return await adb(*args)

    ctl._adb = slow_adb
    await ctl.handle({"type": "wheel", "x": 0.5, "y": 0.5, "dy": 1})  # これが取り直しのきっかけ
    for a in ("down", "up", "down", "move"):  # 取り直し中のタップと、押したままのドラッグ
        await ctl.handle({"type": "pointer", "action": a, "x": 0.1, "y": 0.1})
    gate.set()
    await ctl._refresh_task
    # 押したままのドラッグだけを送り直す(済んだタップと wheel は二重にしない)
    assert ctl._source.writer.sent[5:] == [encode_touch(a, 100, 200, 1000, 2000) for a in ("down", "move")]


async def test_server_eof_makes_later_sends_fail():
    """端末側のサーバが終わったら、以後の入力を ok で返さず失敗させる(接続を閉じて端末の枠を空けさせる)."""
    ctl = Control("dummy")
    reader = asyncio.StreamReader()
    reader.feed_eof()
    ctl._source.reader, ctl._source.writer, ctl._size = reader, _FakeWriter(), (100, 100)
    await ctl._drain()
    with pytest.raises(RuntimeError):
        await ctl.handle({"type": "key", "key": "Enter"})


async def test_send_gives_up_when_the_device_stops_reading(monkeypatch):
    """端末・adb が読まずに止まっても送信で永久に待たない(端末の枠を握り続けない)."""
    monkeypatch.setattr(control, "SEND_TIMEOUT", 0.05)
    ctl = Control("dummy")

    class _Stalled(_FakeWriter):
        async def drain(self):
            await asyncio.sleep(1)

    ctl._source.writer, ctl._size = _Stalled(), (100, 100)
    with pytest.raises(RuntimeError):
        await ctl.handle({"type": "key", "key": "Enter"})
    assert ctl._source.writer.closed


class _FakeClient:
    def __init__(self, serial):
        self.stopped = False

    async def start(self):
        pass

    async def handle(self, raw):
        return {"type": "ack", "seq": raw.get("seq"), "ok": True}

    async def stop(self):
        self.stopped = True


@pytest.fixture
def client(monkeypatch):
    async def require(serial):
        if serial != "emulator-5554":
            raise DeviceNotFound(serial)

    monkeypatch.setattr(app, "require_device", require)
    monkeypatch.setattr(app, "Control", _FakeClient)
    return TestClient(app.app)


def _closed_code(client, first=None):
    with pytest.raises(WebSocketDisconnect) as e, client.websocket_connect(URL) as ws:
        if first is not None:
            ws.send_json(first)
        ws.receive_text()
    return e.value.code


def test_closed_immediately_when_token_unset(client, monkeypatch):
    monkeypatch.delenv("CONTROL_TOKEN", raising=False)
    assert _closed_code(client) == 4403  # auth を送らなくても待たずに閉じる


@pytest.mark.parametrize("first", [
    {"type": "auth", "token": "wrong"},
    {"type": "auth", "token": "ひみつ"},  # ASCII 以外でも例外にならず拒否
    {"type": "auth"},
    {"type": "pointer", "action": "down", "x": 0.5, "y": 0.5},  # auth なし
])
def test_rejects_bad_or_missing_auth(client, monkeypatch, first):
    monkeypatch.setenv("CONTROL_TOKEN", "right")
    assert _closed_code(client, first) == 4403


def test_unknown_device_is_4004(client, monkeypatch):
    monkeypatch.setenv("CONTROL_TOKEN", "right")
    with pytest.raises(WebSocketDisconnect) as e, client.websocket_connect("/api/ws/control/nope") as ws:
        ws.send_json({"type": "auth", "token": "right"})
        ws.receive_text()
    assert e.value.code == 4004


def test_ready_ack_and_second_controller_is_4009(client, monkeypatch):
    monkeypatch.setenv("CONTROL_TOKEN", "right")
    monkeypatch.setattr(app, "SLOT_WAIT", 0.2)
    with client.websocket_connect(URL) as ws:
        ws.send_json({"type": "auth", "token": "right"})
        assert ws.receive_json() == {"type": "ready"}
        ws.send_json({"type": "key", "key": "Enter", "seq": 1})
        assert ws.receive_json() == {"type": "ack", "seq": 1, "ok": True}
        ws.send_text("not json")
        assert ws.receive_json()["type"] == "error"
        assert _closed_code(client, {"type": "auth", "token": "right"}) == 4009
    # 切断後は同じ端末をまた操作できる
    with client.websocket_connect(URL) as ws:
        ws.send_json({"type": "auth", "token": "right"})
        assert ws.receive_json() == {"type": "ready"}


def test_idle_connection_is_closed_and_device_released(client, monkeypatch):
    monkeypatch.setenv("CONTROL_TOKEN", "right")
    monkeypatch.setattr(app, "CONTROL_IDLE_TIMEOUT", 0.2)
    with pytest.raises(WebSocketDisconnect) as e, client.websocket_connect(URL) as ws:
        ws.send_json({"type": "auth", "token": "right"})
        assert ws.receive_json() == {"type": "ready"}
        ws.receive_text()
    assert e.value.code == 1000
    assert "emulator-5554" not in app._controlling


def test_input_reaches_the_device_and_everything_is_cleaned_up(device, monkeypatch):
    """偽の adb を通して、接続から後始末まで。押したまま切れたら指を離し、秘密の値をクリップボードに残さない。"""
    monkeypatch.setenv("CONTROL_TOKEN", "right")
    monkeypatch.setattr(app, "CONTROL_IDLE_TIMEOUT", 0.5)  # 切れるきっかけ。TestClient は抜けるときに後始末を待たない
    with TestClient(app.app).websocket_connect(URL) as ws:
        ws.send_json({"type": "auth", "token": "right"})
        assert ws.receive_json() == {"type": "ready"}
        for message in ({"type": "text", "text": "秘密"}, {"type": "pointer", "action": "down", "x": 0.5, "y": 0.5}):
            ws.send_json(message)
            assert ws.receive_json()["ok"]
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
        deadline = time.time() + 5
        while not device.calls("--remove") and time.time() < deadline:
            time.sleep(0.05)
    sent = (device.root / "control").read_bytes()
    assert sent == b"".join([
        encode_set_clipboard("秘密", paste=True), encode_set_clipboard("", paste=False),
        encode_touch("down", 500, 1000, 1000, 2000), encode_touch("up", 500, 1000, 1000, 2000)])
    assert device.calls("pkill") and device.calls("--remove")
