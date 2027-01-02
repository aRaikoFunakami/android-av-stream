"""画面と音を RTSP で送る口。本物の中継（MediaMTX）に送り、受けたものの時刻を、偽の端末が付けた時刻と照らす。"""

import asyncio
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


@pytest.mark.parametrize("answers", [True, False])
def test_video_that_froze_while_the_screen_was_still_is_restarted(client, device, relay, monkeypatch, answers):
    """止まった画面でも、ときどき更新を頼んで確かめる。応える scrcpy は入れ替えない。"""
    monkeypatch.setattr(hub_module, "STALL_TIMEOUT", 2.0)
    phone(device, moving=20, audio=None)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url, "audio": False})
        until(ws, state="publishing")
        while not (device.root / "refreshes").exists():
            time.sleep(0.02)
        time.sleep(0.5)
        if not answers:
            monkeypatch.setattr(hub_module.Scrcpy, "refresh", lambda self: asyncio.sleep(0))
        before = len(device.calls("app_process"))
        time.sleep(7)
        assert (len(device.calls("app_process")) > before) is not answers


def test_the_last_picture_is_sent_while_a_restarted_scrcpy_shows_nothing(client, device, relay, sent, monkeypatch):
    """画面が消えた端末は、scrcpy を起動し直しても絵を出さない。送るのをやめると、中継から配信が消える。"""
    monkeypatch.setattr(hub_module, "STALL_TIMEOUT", 1.0)
    monkeypatch.setattr(hub_module.Scrcpy, "refresh", lambda self: asyncio.sleep(0))
    phone(device, moving=20, audio=None)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url, "audio": False})
        until(ws, state="publishing")
        before = len(device.calls("app_process"))
        device.set(runs=[(b"\x00h264" + bytes(8), False)] * 3, live=0)
        while len(device.calls("app_process")) == before:
            time.sleep(0.1)
        time.sleep(2)
        sent[-1].clear()
        time.sleep(3)
        assert 2 <= len(sent[-1]) <= 4
        assert len(device.calls("app_process")) == before + 1
        assert abs(sent[-1][-1][0][1].pts - device_us()) < 1.5e6


def test_a_failure_to_open_the_local_socket_is_retried(client, device, relay, monkeypatch):
    phone(device, moving=900, audio=None)
    real, tries = asyncio.start_server, []

    async def fails_once(*args, **kwargs):
        tries.append(1)
        if len(tries) == 1:
            raise OSError("Too many open files")
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncio, "start_server", fails_once)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url, "audio": False})
        until(ws, state="publishing")


@pytest.mark.parametrize("url", ["rtsp://user:hid/den@127.0.0.1:9/x", "rtsp://user:hid[den@127.0.0.1/x"])
def test_password_in_a_malformed_url_is_never_shown(client, device, caplog, url):
    caplog.set_level(logging.DEBUG)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": url})
        closed = ws.receive()
    assert closed["code"] == app_module.BAD_REQUEST
    assert "hid" not in closed["reason"] and "hid" not in caplog.text


@pytest.mark.parametrize("request_", [{}, {"url": 1}, {"url": "rtsp:///x"}, {"url": "http://x/"}, {"url": "rtsp://x/", "audio": "yes"}, []])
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


@pytest.fixture
def sent(monkeypatch):
    """FFmpeg に渡したもの。配信 1 回ごとの並び"""
    outputs, init, send = [], publish_module._Output.__init__, publish_module._Output.send
    monkeypatch.setattr(publish_module._Output, "__init__", lambda self, *a: (init(self, *a), outputs.append([]))[0])
    monkeypatch.setattr(publish_module._Output, "send", lambda self, items: (outputs[-1].append(items), send(self, items))[1])
    return outputs


def push(client, at, frames, key=True):
    """端末から映像が届いたことにする"""
    hub = app_module._hubs["emulator-5554"]

    def put():
        hub.clock.seen(at, time.monotonic())
        hub._publish(hub_module.Packet(at, key, frames))
    client.portal.call(put)


def device_us():
    return time.monotonic_ns() // 1000


def test_media_passes_the_relay_from_the_start(client, device, relay):
    """中継は、時刻の通知が来るまでの分を捨てる。始めてすぐの分も捨てられない。音はステレオと伝わる。"""
    phone(device, moving=600, audio_rate=True)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url})
        until(ws, state="publishing")
        begin = time.monotonic()
        with av.open(relay.url, options={"rtsp_transport": "tcp", "analyzeduration": "1000000"}, timeout=8) as container:
            left = {"video", "audio"}
            for p in container.demux():
                left.discard(p.stream.type)
                if not left:
                    break
        assert time.monotonic() - begin < 3
        with socket.create_connection(("127.0.0.1", relay.port)) as s:
            s.sendall(f"DESCRIBE {relay.url} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\n\r\n".encode())
            time.sleep(0.3)
            assert b"sprop-stereo=1" in s.recv(65536)


def test_leaving_stops_everything_even_if_large_pictures_fill_the_connection(client, device, relay, monkeypatch):
    monkeypatch.setattr(hub_module, "IDLE_TIMEOUT", 0.05)
    phone(device, moving=900, audio=None)
    filler = b"\x00\x00\x00\x01\x06\x05" + b"\x55" * 60_000
    (device.root / "frames").write_text(json.dumps([(p + filler).hex() for p in packets("red")]))
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url, "audio": False})
        until(ws, state="publishing")
        relay.process.send_signal(signal.SIGSTOP)
        time.sleep(4)
        ws.close()  # with を抜けると TestClient が処理を取り消すので、その前に、切っただけで終わるかを見る
        deadline = time.monotonic() + 12
        while app_module._publishing and time.monotonic() < deadline:
            time.sleep(0.1)
        stuck = bool(app_module._publishing)
        relay.stop()  # 止まったままだと、失敗したときにテストが終わらない
    assert not stuck


def test_a_device_restart_between_runs_does_not_shift_the_time(client, device, relay, sent):
    phone(device, moving=600, audio_rate=True, uptime_us=100 * 3600 * 10**6)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url})
        until(ws, state="publishing")
    client.portal.call(app_module._hubs["emulator-5554"]._task.cancel)
    time.sleep(0.5)
    sent.clear()
    phone(device, moving=600, audio_rate=True, uptime_us=0)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url})
        until(ws, state="publishing")
        time.sleep(3)
        assert len(sent) == 1
        assert all(abs(p.pts - device_us()) < 10e6 for items in sent[0] for _, p in items)


def test_a_clock_that_went_back_reconnects_only_once(client, device, relay, sent, monkeypatch):
    """端末が眠っている間は、端末の時計だけが止まる。"""
    monkeypatch.setattr(hub_module.Clock, "WINDOW", 0.5)
    phone(device, moving=20, audio=None)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url, "audio": False})
        until(ws, state="publishing")
        time.sleep(2)
        sent.clear()
        picture, late = packets("blue")[0], 5_000_000
        for _ in range(90):
            push(client, device_us() - late, picture)
            time.sleep(1 / 30)
        assert len(sent) == 1
        assert len(sent[0]) > 40 and abs(sent[0][-1][0][1].pts - (device_us() - late)) < 1e6


def test_late_video_is_not_taken_for_a_clock_that_went_back(client, device, relay, sent):
    """端末との通信がつまり、たまった絵がまとめて届いても、配信を切らない。"""
    phone(device, moving=20, audio=None)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url, "audio": False})
        until(ws, state="publishing")
        time.sleep(2)
        connections, picture, began = len(sent), packets("blue")[0], device_us()
        time.sleep(3)
        for i in range(90):
            push(client, began + i * 33_333, picture)
        for _ in range(120):
            push(client, device_us(), picture)
            time.sleep(1 / 30)
        assert len(sent) == connections
        assert abs(sent[-1][-1][0][1].pts - device_us()) < 1e6


def test_audio_stamped_almost_at_once_does_not_reconnect(client, device, relay, sent):
    phone(device, moving=600, audio_rate=True, audio_bunched=True)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url})
        until(ws, state="publishing", audio="on")
        time.sleep(3)
        assert len(sent) == 1


def test_video_later_than_audio_does_not_reconnect(client, device, relay, sent):
    """映像だけが遅れ続けても、つなぎ直しを繰り返さない。"""
    phone(device, moving=20, audio_rate=True)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url})
        until(ws, state="publishing", audio="on")
        time.sleep(2)
        connections = len(sent)
        for _ in range(8):
            push(client, device_us() - 4_000_000, packets("blue")[0])
            time.sleep(1)  # 間があくので、送り直しがはさまる
        assert len(sent) == connections


def test_movement_right_after_a_refresh_is_not_replayed(client, device, relay, sent):
    """更新を頼んだ直後の動きを、更新への応えと取り違えない。取り違えると、送り直すたびに動く前の絵に戻る。"""
    phone(device, moving=20, audio=None)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url, "audio": False})
        until(ws, state="publishing")
        while not (device.root / "refreshes").exists():
            time.sleep(0.02)
        time.sleep(0.5)
        red, blue = packets("red"), packets("blue")
        for i in range(8):
            push(client, device_us(), (red if i < 4 else blue)[min(i, 1)], key=i == 0)
            time.sleep(1 / 30)
        time.sleep(3)
        sent[-1].clear()
        time.sleep(1.5)
    assert [len(items) for items in sent[-1]] and {len(items) for items in sent[-1]} == {1}


def test_video_that_does_not_answer_a_refresh_is_restarted(client, device, relay, monkeypatch):
    """映像だけが止まった scrcpy の、古い絵を送り続けない。"""
    monkeypatch.setattr(hub_module, "STALL_TIMEOUT", 1.0)
    monkeypatch.setattr(hub_module.Scrcpy, "refresh", lambda self: asyncio.sleep(0))
    phone(device, moving=20, audio=None)
    with client.websocket_connect(PUBLISH) as ws:
        ws.send_json({"url": relay.url, "audio": False})
        until(ws, state="publishing")
        before = len(device.calls("app_process"))
        time.sleep(7)  # 1.5 秒おきに 3 回頼んでから入れ替える
        assert len(device.calls("app_process")) > before
