"""外への口。偽の adb を通して、サービス全体を動かす。"""

import asyncio
import io
import time

import pytest
from conftest import packets, scrcpy_bytes
from fastapi.testclient import TestClient
from PIL import Image
from starlette.websockets import WebSocketDisconnect

from android_av_stream import app as app_module
from android_av_stream import hub as hub_module
from android_av_stream.capture import Capture
from android_av_stream.hub import Subscription
from android_av_stream.scrcpy import Packet, split_nals

KEY = 1 << 61


def clip(name, start=0):
    return [((KEY if i == 0 else 0) | (start + i) * 33_333, d) for i, d in enumerate(packets(name))]


@pytest.fixture
def client(device, monkeypatch):
    monkeypatch.setattr(app_module, "_hubs", {})
    monkeypatch.setattr(app_module, "CAPTURE_TIMEOUT", 1.0)
    monkeypatch.setattr(hub_module, "RETRY_DELAY", 0.2)
    with TestClient(app_module.app) as c:
        yield c


def shot(ws, **extra):
    ws.send_json({"type": "capture", "format": "jpeg", "quality": 80, "save": False, **extra})
    meta = ws.receive_json()
    return meta, ws.receive_bytes() if meta["type"] == "capture_result" else None


def color(jpeg):
    """JPEG の真ん中の色（BT.601・全範囲として読む。画像を見るソフトと同じ読み方）。"""
    image = Image.open(io.BytesIO(jpeg)).convert("RGB")
    return image.size, image.getpixel((image.width // 2, image.height // 2))


def test_docs_answers_the_health_check(client):
    assert client.get("/docs").status_code == 200


def test_stream_sends_one_nal_per_message(client, device):
    device.set(runs=[(scrcpy_bytes(clip("red")), False)])
    expected = [nal for p in packets("red") for nal in split_nals(p)]
    with client.websocket_connect("/api/ws/stream/emulator-5554") as ws:
        assert [ws.receive_bytes() for _ in expected] == expected


def test_leaving_a_still_screen_stops_scrcpy(client, device, monkeypatch):
    """画面が止まっていて送る物が無くても、受け手が離れたら scrcpy を止める。"""
    monkeypatch.setattr(hub_module, "IDLE_TIMEOUT", 0.05)
    device.set(runs=[(scrcpy_bytes(clip("red")), False)])
    with client.websocket_connect("/api/ws/stream/emulator-5554") as ws:
        ws.receive_bytes()
    deadline = time.time() + 5
    while not device.calls("pkill") and time.time() < deadline:
        time.sleep(0.05)
    assert device.calls("pkill")


@pytest.mark.parametrize("kind", ["stream", "capture", "control"])
def test_browsers_are_refused(client, kind):
    """利用者が開いた無関係のページから、手元のサービスの画面を読めないようにする。"""
    url = f"/api/ws/{kind}/emulator-5554"
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(url, headers={"Origin": "http://evil.example"}):
        pass


def test_only_the_exact_serial_is_accepted(client):
    """adb が受け付ける別名を通すと、同じ端末を 2 人が同時に操作できてしまう。"""
    with client.websocket_connect("/api/ws/stream/model:Pixel") as ws, pytest.raises(WebSocketDisconnect) as e:
        ws.receive_bytes()
    assert e.value.code == 4004


@pytest.mark.parametrize("kind", ["stream", "capture"])
def test_missing_device_is_4004(client, device, kind):
    device.set(state="gone")
    with client.websocket_connect(f"/api/ws/{kind}/nope") as ws, pytest.raises(WebSocketDisconnect) as e:
        ws.receive_text()
    assert e.value.code == 4004


def test_stream_closes_with_an_error_when_video_cannot_start(client, device, monkeypatch):
    monkeypatch.setattr(hub_module, "MAX_ATTEMPTS", 1)
    device.set(exits="Could not create encoder")
    with client.websocket_connect("/api/ws/stream/emulator-5554") as ws, pytest.raises(WebSocketDisconnect) as e:
        ws.receive_bytes()
    assert e.value.code == 1011 and "Could not create encoder" in e.value.reason


def test_capture_returns_the_last_frame_with_true_colors(client, device):
    """回転の前後を続けて流す。返るのは最後の絵で、大きさも色も元のまま。"""
    device.set(runs=[(scrcpy_bytes(clip("red") + clip("blue", 20)), False)])
    with client.websocket_connect("/api/ws/capture/emulator-5554") as ws:
        shot(ws)
        time.sleep(0.5)
        meta, jpeg = shot(ws)
    assert (meta["width"], meta["height"], meta["bytes"], meta["path"]) == (240, 320, len(jpeg), None)
    size, rgb = color(jpeg)
    assert size == (240, 320)
    assert all(abs(a - b) <= 6 for a, b in zip(rgb, (0, 0, 255))), rgb


async def test_capture_never_shows_the_backlog(monkeypatch):
    """見ている人がいる所に後からつないで、すぐ撮る。溜まっていた古い絵ではなく、今の絵を返す。"""
    gop = [Packet(i, i % 12 == 0, d) for i, d in enumerate(packets("red") + packets("blue"))]
    session = Capture()
    decode = session._decode
    monkeypatch.setattr(session, "_decode", lambda data: (time.sleep(0.01), decode(data))[1])
    task = asyncio.create_task(session.run(Subscription(gop)))
    assert (await session.jpeg(80, new=False, timeout=2))[1:] == (240, 320)
    task.cancel()


def test_capture_red_is_not_shifted(client, device):
    device.set(runs=[(scrcpy_bytes(clip("red")), False)])
    with client.websocket_connect("/api/ws/capture/emulator-5554") as ws:
        _, rgb = color(shot(ws)[1])
    assert all(abs(a - b) <= 6 for a, b in zip(rgb, (255, 0, 0))), rgb


def test_still_screen_falls_back_to_the_current_frame(client, device):
    device.set(runs=[(scrcpy_bytes(clip("red")), False)])
    with client.websocket_connect("/api/ws/capture/emulator-5554") as ws:
        assert shot(ws)[0]["type"] == "capture_result"
        time.sleep(0.3)
        assert shot(ws, wait_for_new_frame=True)[0]["type"] == "capture_result"


def test_quality_changes_the_size(client, device):
    device.set(runs=[(scrcpy_bytes(clip("red")), False)])
    with client.websocket_connect("/api/ws/capture/emulator-5554") as ws:
        for quality in (0, 101, "80", None):
            assert shot(ws, quality=quality)[0]["code"] == "BAD_REQUEST"
        assert shot(ws, quality=1)[0]["type"] == shot(ws, quality=100)[0]["type"] == "capture_result"


def test_old_frame_is_not_returned_after_the_video_broke(client, device):
    """scrcpy が落ちた後に新しい絵が来ないなら、古い絵を今の画面として返さない。"""
    device.set(runs=[(scrcpy_bytes(clip("red")), True), (scrcpy_bytes([]), False)])
    with client.websocket_connect("/api/ws/capture/emulator-5554") as ws:
        time.sleep(1.5)
        assert shot(ws)[0]["code"] == "CAPTURE_TIMEOUT"


def test_capture_recovers_after_scrcpy_restarts(client, device):
    device.set(runs=[(scrcpy_bytes(clip("red")), True), (scrcpy_bytes(clip("blue")), False)])
    with client.websocket_connect("/api/ws/capture/emulator-5554") as ws:
        deadline = time.time() + 15
        while (meta := shot(ws)[0]).get("width") != 240 and time.time() < deadline:
            time.sleep(0.1)
        assert meta.get("width") == 240


def test_a_receiver_that_stops_reading_is_dropped(client, device, monkeypatch):
    """待ち続けると、誰も見ていないのに端末の取り込みが止まらない。"""
    async def stuck(self, data):
        await asyncio.Event().wait()

    monkeypatch.setattr(app_module.WebSocket, "send_bytes", stuck)
    monkeypatch.setattr(app_module, "SEND_TIMEOUT", 0.1)
    device.set(runs=[(scrcpy_bytes(clip("red")), False)])
    with client.websocket_connect("/api/ws/stream/emulator-5554") as ws, pytest.raises(WebSocketDisconnect) as e:
        ws.receive_bytes()
    assert e.value.code == 1011 and not app_module._hubs["emulator-5554"]._subscriptions


def test_capture_closes_when_video_cannot_continue(client, device, monkeypatch):
    """開いたままにすると、端末が戻っても失敗し続け、ほかの受け手が離れても scrcpy が止まらない。"""
    monkeypatch.setattr(hub_module, "MAX_ATTEMPTS", 1)
    device.set(exits="Could not create encoder")
    with client.websocket_connect("/api/ws/capture/emulator-5554") as ws, pytest.raises(WebSocketDisconnect) as e:
        ws.receive_text()
    assert e.value.code == 1011 and not app_module._hubs["emulator-5554"]._subscriptions


@pytest.mark.parametrize("bad", ["not json", "[]", '{"type": "x"}', '{"type": "capture", "save": true}'])
def test_bad_capture_requests_are_answered(client, device, bad):
    device.set(runs=[(scrcpy_bytes(clip("red")), False)])
    with client.websocket_connect("/api/ws/capture/emulator-5554") as ws:
        ws.send_text(bad)
        assert ws.receive_json()["code"] == "BAD_REQUEST"
        ws.send_json({"type": "capture", "format": "png"})
        assert ws.receive_json()["code"] == "UNSUPPORTED_FORMAT"


def test_stalled_video_is_replaced_before_a_capture(client, device, monkeypatch):
    """scrcpy が動いたまま映像だけ来なくなったら、撮影をきっかけに入れ替え、古い絵を今の画面として返さない。"""
    monkeypatch.setattr(hub_module, "STALL_TIMEOUT", 0.5)
    device.set(runs=[(scrcpy_bytes(clip("red")), False), (scrcpy_bytes(clip("blue")), False)])
    with client.websocket_connect("/api/ws/capture/emulator-5554") as ws:
        assert color(shot(ws)[1])[1][0] > 200
        time.sleep(0.6)
        deadline = time.time() + 15
        while (jpeg := shot(ws)[1]) is None and time.time() < deadline:  # 新しい絵が届くまでは CAPTURE_TIMEOUT
            pass
        assert color(jpeg)[1][2] > 200, "止まる前の絵を返した"
    assert len(device.calls("app_process")) >= 2


def test_restart_replaces_scrcpy_without_closing_receivers(client, device):
    device.set(runs=[(scrcpy_bytes(clip("red")), False), (scrcpy_bytes(clip("blue")), False)])
    red = [nal for p in packets("red") for nal in split_nals(p)]
    blue = [nal for p in packets("blue") for nal in split_nals(p)]
    with client.websocket_connect("/api/ws/stream/emulator-5554") as ws:
        assert [ws.receive_bytes() for _ in red] == red
        response = client.post("/api/sessions/emulator-5554/restart")
        assert (response.status_code, response.json()) == (200, {"serial": "emulator-5554", "status": "restarted"})
        assert [ws.receive_bytes() for _ in blue] == blue
        assert len(device.calls("pkill")) == 1 and len(device.calls("app_process")) == 2


def test_restart_without_a_stream_is_404(client):
    assert client.post("/api/sessions/emulator-5554/restart").status_code == 404


def test_restart_is_502_when_no_video_comes(client, device, monkeypatch):
    monkeypatch.setattr(app_module, "RESTART_TIMEOUT", 0.5)
    device.set(runs=[(scrcpy_bytes(clip("red")), False), (scrcpy_bytes([]), False)])
    with client.websocket_connect("/api/ws/stream/emulator-5554") as ws:
        ws.receive_bytes()
        assert client.post("/api/sessions/emulator-5554/restart").status_code == 502


def test_restart_from_a_browser_is_refused(client, device):
    device.set(runs=[(scrcpy_bytes(clip("red")), False)])
    with client.websocket_connect("/api/ws/stream/emulator-5554") as ws:
        ws.receive_bytes()
        response = client.post("/api/sessions/emulator-5554/restart", headers={"origin": "http://evil.example"})
        assert response.status_code == 403
    assert len(device.calls("app_process")) == 1
