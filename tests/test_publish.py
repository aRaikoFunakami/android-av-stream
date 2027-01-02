"""画面と音を RTSP で送る口。本物の中継（MediaMTX）に送り、受けたものの時刻を、偽の端末が付けた時刻と照らす。"""

import itertools
import json
import logging
import os
import signal
import socket
import subprocess
import time

import av
import pytest
from conftest import packets
from fastapi.testclient import TestClient

from android_av_stream import app as app_module
from android_av_stream import hub as hub_module
from android_av_stream import publish as publish_module

AUDIO_HEAD = b"\x00opus"
PUBLISH = "/api/ws/publish/emulator-5554"


class Relay:
    def __init__(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"rtsp://127.0.0.1:{self.port}/device"
        self.start()

    def start(self):
        off = {f"MTX_{name}": "no" for name in ("RTMP", "HLS", "WEBRTC", "SRT", "MOQ")}
        self.process = subprocess.Popen(["mediamtx"], stdout=subprocess.DEVNULL, env={
            **os.environ, **off, "MTX_RTSPADDRESS": f"127.0.0.1:{self.port}", "MTX_RTSPTRANSPORTS": "tcp",
            "MTX_PATHDEFAULTS_USEABSOLUTETIMESTAMP": "yes", "MTX_PATHS_DEVICE_SOURCE": "publisher"})
        for _ in range(100):
            try:
                return socket.create_connection(("127.0.0.1", self.port)).close()
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("the relay did not start")

    def stop(self):
        self.process.send_signal(signal.SIGCONT)
        self.process.kill()
        self.process.wait()

    def receive(self, seconds):
        """(種類, 受けた時刻の目盛り（秒）, 端末が付けた時刻（秒）) の並び。

        最初の 1 秒は捨てる。中継の時刻の通知（RTCP）より前に届いた分は、時刻が合わない。受け手の録画も同じ 1 秒を使わない"""
        got = []
        with av.open(self.url, options={"rtsp_transport": "tcp", "analyzeduration": "1000000"}, timeout=8) as container:
            begin = None
            for p in container.demux():
                begin = begin or time.monotonic()
                if p.size and p.pts is not None and time.monotonic() > begin + 1:
                    data = bytes(p)
                    at = data.index(b"\x06\x05") + 2 if p.stream.type == "video" else 1
                    got.append((p.stream.type, float(p.pts * p.time_base), int(data[at:at + 16], 16) / 1e6))
                if time.monotonic() > begin + 1 + seconds:
                    break
        return got


@pytest.fixture
def relay():
    relay = Relay()
    yield relay
    relay.stop()


@pytest.fixture
def client(device, monkeypatch):
    monkeypatch.setattr(app_module, "_hubs", {})
    monkeypatch.setattr(app_module, "_publishing", set())
    monkeypatch.setattr(publish_module, "RETRY_DELAY", 0.1)
    with TestClient(app_module.app) as c:
        yield c


def phone(device, moving, audio=AUDIO_HEAD, **config):
    """moving コマだけ動いてから止まる端末"""
    (device.root / "frames").write_text(json.dumps([p.hex() for p in packets("red")]))
    if audio is not None:
        (device.root / "audio").write_bytes(audio)
    device.set(runs=[(b"", False)], live=moving, **config)


def until(ws, **wanted):
    while True:
        status = ws.receive_json()
        if all(status[k] == v for k, v in wanted.items()):
            return status


@pytest.mark.parametrize("uptime_hours", [0, 8, 26.5, 24 * 30])
def test_video_and_audio_keep_the_device_time(client, device, relay, uptime_hours):
    """端末を起動してから何時間たっていても、映像と音の時刻の関係が変わらない。"""
    phone(device, moving=600, audio_rate=True, uptime_us=round(uptime_hours * 3600e6))
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url, "audio": True})
        assert until(ws, state="publishing")["audio"] == "on"
        got = relay.receive(5)
    audio = sorted(t - at for kind, t, at in got if kind == "audio")
    base = audio[len(audio) // 2]
    video = [t - at - base for kind, t, at in got if kind == "video"]
    assert len(audio) > 100 and len(video) > 60
    print(f"映像 {len(video)} 枚のずれ: 最大 {max(map(abs, video)) * 1000:.2f} ms、音 {len(audio)} 個の幅: {(audio[-1] - audio[0]) * 1000:.2f} ms")
    assert max(map(abs, video)) < 0.05
    assert audio[-1] - audio[0] < 0.05


def test_still_screen_keeps_sending_the_current_picture(client, device, relay):
    phone(device, moving=20, audio_rate=True)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url})
        until(ws, state="publishing")
        time.sleep(2)
        got = [x for x in relay.receive(5) if x[0] == "video"]
    assert len(got) >= 4
    assert len({at for _, _, at in got}) == 1  # 更新した絵だけで、止まる前の絵に戻らない
    assert all(0.8 < b[1] - a[1] < 1.4 for a, b in itertools.pairwise(got))
    assert len((device.root / "refreshes").read_text().splitlines()) == 1  # 端末の圧縮をやり直させるのは 1 回だけ


def test_movement_after_a_still_screen_keeps_the_device_time(client, device, relay, monkeypatch):
    """送り直した絵の時刻が、その後に届く本物の絵の時刻を押し出さない。"""
    sent = []
    send = publish_module._Output.send
    monkeypatch.setattr(publish_module._Output, "send", lambda self, items: (sent.extend(items), send(self, items))[1])
    phone(device, moving=20, audio_rate=True)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url})
        until(ws, state="publishing")
        time.sleep(2.5)
        hub = app_module._hubs["emulator-5554"]
        mark = len(sent)
        at = time.monotonic_ns() // 1000 - 200_000  # 0.2 秒前に撮った絵が、今届いた
        client.portal.call(hub._publish, hub_module.Packet(at, True, packets("blue")[0]))
        time.sleep(0.3)
    assert at in [p.pts for audio, p in sent[mark:] if not audio]


@pytest.mark.parametrize("audio", [AUDIO_HEAD[:1] + bytes(4), None])
def test_video_continues_without_audio(client, device, relay, monkeypatch, audio):
    """端末が音を断ったときも、何も届かないときも、映像は送る。"""
    monkeypatch.setattr(publish_module, "AUDIO_START", 0.5)
    monkeypatch.setattr("android_av_stream.scrcpy.CONNECT_TIMEOUT", 1.0)
    phone(device, moving=600, audio=audio)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url})
        until(ws, state="publishing")
        assert {kind for kind, _, _ in relay.receive(2)} == {"video"}
        assert until(ws, audio="unavailable")["audio_reason"]


def test_audio_is_not_taken_unless_asked(client, device, relay):
    phone(device, moving=60)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url, "audio": False})
        assert until(ws, state="publishing")["audio"] == "off"
    assert not device.calls("audio=true")


def test_publishing_resumes_when_the_relay_comes_back(client, device, relay):
    phone(device, moving=600, audio_rate=True)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url})
        until(ws, state="publishing")
        relay.stop()
        until(ws, state="connecting")
        relay.start()
        until(ws, state="publishing")
        assert {kind for kind, _, _ in relay.receive(2)} == {"video", "audio"}


def test_leaving_stops_everything_even_if_the_relay_hangs(client, device, relay, monkeypatch):
    monkeypatch.setattr(hub_module, "IDLE_TIMEOUT", 0.05)
    phone(device, moving=600, audio_rate=True)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url})
        until(ws, state="publishing")
        relay.process.send_signal(signal.SIGSTOP)
        time.sleep(1)
    deadline = time.monotonic() + 15
    while len(device.calls("pkill")) < 2 and time.monotonic() < deadline:
        time.sleep(0.1)
    assert len(device.calls("pkill")) == 2
    assert not app_module._publishing


def test_password_in_the_url_is_never_shown(client, device, caplog):
    caplog.set_level(logging.DEBUG)
    phone(device, moving=60, audio=None)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": "rtsp://user:hidden@127.0.0.1:9/x", "audio": False})
        status = until(ws, state="connecting")
        while not status["reason"]:
            status = ws.receive_json()
    assert "hidden" not in json.dumps(status) and "hidden" not in caplog.text


@pytest.mark.parametrize("request_", [{}, {"url": "http://x/"}, {"url": "rtsp://x/", "audio": "yes"}, []])
def test_bad_requests_are_refused(client, request_):
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json(request_)
        assert ws.receive()["code"] == app_module.BAD_REQUEST


def test_second_publisher_is_refused(client, device, relay, monkeypatch):
    monkeypatch.setattr(app_module, "SLOT_WAIT", 0.2)
    phone(device, moving=60, audio=None)
    with client.websocket_connect(PUBLISH) as first:
        first.send_json({"url": relay.url, "audio": False})
        until(first, state="publishing")
        with client.websocket_connect(PUBLISH) as second:
            second.send_json({"url": relay.url})
            assert second.receive()["code"] == app_module.BUSY
