"""外への口。仕様は README.md。

ブラウザに直接見せない前提で作っている。映像・スクリーンショット・入れ替えの口には認証が無い。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from collections.abc import Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect

from .capture import Capture
from .control import Control
from .hub import Hub, StreamEnded
from .publish import Publisher
from .scrcpy import DeviceNotFound, require_device, split_nals

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

BAD_REQUEST, NOT_FOUND, FORBIDDEN, BUSY, FAILED = 4000, 4004, 4403, 4009, 1011
CAPTURE_TIMEOUT = 5.0
AUTH_TIMEOUT = 5.0
RESTART_TIMEOUT = 10.0  # 入れ替えた scrcpy から最初の絵が届くのを待つ時間
SEND_TIMEOUT = 10.0  # 読まなくなった受け手を、いつまでも待たない。待つと端末の取り込みが止まらない
SLOT_WAIT = 5.0  # 直前の操作の接続の後始末を待つ時間。画面の再読み込みで BUSY にしない
CONTROL_IDLE_TIMEOUT = float(os.environ.get("CONTROL_IDLE_TIMEOUT", "600"))  # 入力が無いまま端末を占有し続けない

_hubs: dict[str, Hub] = {}
_controlling: set[str] = set()
_publishing: set[str] = set()


@asynccontextmanager
async def _lifespan(_: FastAPI):
    yield
    await asyncio.gather(*(hub.close() for hub in _hubs.values()))


app = FastAPI(title="android-av-stream", lifespan=_lifespan)


async def _accept(websocket: WebSocket) -> bool:
    """ブラウザからの接続を断る。利用者が開いた無関係のページから、手元のこのサービスにつながれるのを防ぐ。"""
    if "origin" in websocket.headers:  # ブラウザは必ず付け、ページからは消せない
        await websocket.close(code=FORBIDDEN)
        return False
    await websocket.accept()
    return True


async def _close(websocket: WebSocket, code: int, reason: str) -> None:
    reason = reason.encode()[:120].decode(errors="ignore")  # 123 バイトまで
    try:
        await asyncio.wait_for(websocket.close(code=code, reason=reason), timeout=SEND_TIMEOUT)
    except (RuntimeError, TimeoutError):  # 相手が先に閉じたか、読んでいない
        pass


async def _send_bytes(websocket: WebSocket, data: bytes) -> None:
    try:
        await asyncio.wait_for(websocket.send_bytes(data), timeout=SEND_TIMEOUT)
    except TimeoutError:
        raise StreamEnded("receiver stopped reading") from None


async def _check_device(websocket: WebSocket, serial: str) -> bool:
    try:
        await require_device(serial)
        return True
    except DeviceNotFound:
        await _close(websocket, NOT_FOUND, f"Device {serial} not found")
    except (OSError, RuntimeError) as e:
        logger.error("could not check device %s: %s", serial, e)
        await _close(websocket, FAILED, "adb is not available")
    return False


async def _first(*coroutines: Coroutine) -> None:
    """どれか 1 つが終わったら残りも止める。その 1 つの例外は呼び出し元に出す。"""
    tasks = [asyncio.create_task(c) for c in coroutines]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks)  # gather だと、外からの取り消しの理由が消え、anyio が自分の取り消しだと分からなくなる


@app.websocket("/api/ws/stream/{serial}")
async def stream(websocket: WebSocket, serial: str) -> None:
    if not await _accept(websocket) or not await _check_device(websocket, serial):
        return

    async def until_client_leaves() -> None:  # 画面が止まっていると送る物が無く、送信の失敗では切断に気づけない
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass

    async with _hubs.setdefault(serial, Hub(serial)).subscribe() as subscription:
        async def send() -> None:
            async for packet in subscription:
                for nal in split_nals(packet.data):
                    await _send_bytes(websocket, nal)

        try:
            await _first(send(), until_client_leaves())
        except StreamEnded as e:
            await _close(websocket, FAILED, str(e))
        except WebSocketDisconnect:
            pass


@app.websocket("/api/ws/capture/{serial}")
async def capture(websocket: WebSocket, serial: str) -> None:
    if not await _accept(websocket) or not await _check_device(websocket, serial):
        return
    hub = _hubs.setdefault(serial, Hub(serial))
    async with hub.subscribe() as subscription:
        session = Capture()

        async def answer() -> None:
            while True:
                await _answer_capture(websocket, serial, session, hub)

        try:
            await _first(answer(), session.run(subscription))
        except StreamEnded as e:
            await _close(websocket, FAILED, str(e))
        except WebSocketDisconnect:
            pass


async def _answer_capture(websocket: WebSocket, serial: str, session: Capture, hub: Hub) -> None:
    async def error(code: str, message: str) -> None:
        await websocket.send_json({"type": "error", "code": code, "message": message})

    try:
        request = json.loads(await websocket.receive_text())
    except (json.JSONDecodeError, KeyError):  # KeyError はバイナリのメッセージ
        return await error("BAD_REQUEST", "invalid JSON")
    if not isinstance(request, dict) or request.get("type") != "capture":
        return await error("BAD_REQUEST", "Unknown message type")
    if request.get("format", "jpeg") != "jpeg":
        return await error("UNSUPPORTED_FORMAT", f"format {request['format']} is not supported")
    if request.get("save"):
        return await error("BAD_REQUEST", "save is not supported")
    quality = request.get("quality", 80)
    if not isinstance(quality, int) or not 1 <= quality <= 100:
        return await error("BAD_REQUEST", "quality must be an integer in 1..100")
    if hub.restart_if_stalled():
        session.forget()
    try:
        jpeg, width, height = await session.jpeg(
            quality, new=bool(request.get("wait_for_new_frame")), timeout=CAPTURE_TIMEOUT
        )
    except TimeoutError:
        return await error("CAPTURE_TIMEOUT", "Timed out waiting for a decoded frame")
    await websocket.send_json({
        "type": "capture_result", "capture_id": str(uuid4()), "captured_at": datetime.now(UTC).isoformat(),
        "serial": serial, "width": width, "height": height, "bytes": len(jpeg), "path": None,
    })
    await _send_bytes(websocket, jpeg)


async def _take_slot(slots: set[str], serial: str) -> bool:
    """1 端末につき 1 接続にする。直前の接続の後始末が終わるのを少し待つ。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SLOT_WAIT
    while serial in slots and loop.time() < deadline:
        await asyncio.sleep(0.1)
    if serial in slots:
        return False
    slots.add(serial)
    return True


def _is_rtsp(url: object) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme == "rtsp" and bool(parts.hostname) and parts.port != 0
    except (AttributeError, TypeError, ValueError):  # 例外の文には URL の一部（パスワード）が入りうるので、出さない
        return False


@app.websocket("/api/ws/publish/{serial}")
async def publish(websocket: WebSocket, serial: str) -> None:
    """端末の画面と音を RTSP で送る。つないでいる間だけ送る。"""
    if not await _accept(websocket):
        return
    try:
        request = json.loads(await asyncio.wait_for(websocket.receive_text(), timeout=AUTH_TIMEOUT))
    except (TimeoutError, json.JSONDecodeError, KeyError):
        request = None
    except WebSocketDisconnect:
        return
    url, audio = (request.get("url"), request.get("audio", True)) if isinstance(request, dict) else (None, None)
    if not _is_rtsp(url) or not isinstance(audio, bool):
        return await _close(websocket, BAD_REQUEST, 'expected {"url": "rtsp://...", "audio": true}')
    if not await _check_device(websocket, serial):
        return
    if not await _take_slot(_publishing, serial):
        return await _close(websocket, BUSY, "Device is already being published")

    async def until_client_leaves() -> None:
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass

    async def notify(status: dict) -> None:
        try:
            await asyncio.wait_for(websocket.send_json(status), timeout=SEND_TIMEOUT)
        except TimeoutError:
            raise StreamEnded("receiver stopped reading") from None

    try:
        await _first(Publisher(_hubs.setdefault(serial, Hub(serial)), url, audio, notify).run(), until_client_leaves())
    except StreamEnded as e:
        await _close(websocket, FAILED, str(e))
    except WebSocketDisconnect:
        pass
    finally:
        _publishing.discard(serial)


@app.post("/api/sessions/{serial}/restart")
async def restart(serial: str, request: Request) -> dict[str, str]:
    """端末の scrcpy-server を入れ替える。映像とスクリーンショットの受け手は切らない。"""
    if "origin" in request.headers:  # WebSocket の口と同じく、ブラウザからの直接の要求を断る
        raise HTTPException(403, "Forbidden")
    hub = _hubs.get(serial)
    if hub is None or not hub.running:
        raise HTTPException(404, f"No active stream for {serial}")
    if not await hub.restart(RESTART_TIMEOUT):
        raise HTTPException(502, f"No new video from {serial} (waited up to {RESTART_TIMEOUT:g}s)")
    return {"serial": serial, "status": "restarted"}


async def _authenticate(websocket: WebSocket, expected: str) -> bool:
    """トークンは最初のメッセージで受ける。URL に載せるとアクセスログに残る。"""
    try:
        first = json.loads(await asyncio.wait_for(websocket.receive_text(), timeout=AUTH_TIMEOUT))
    except (TimeoutError, json.JSONDecodeError, KeyError, WebSocketDisconnect):
        return False
    token = first.get("token") if isinstance(first, dict) and first.get("type") == "auth" else None
    return isinstance(token, str) and secrets.compare_digest(token.encode(errors="replace"), expected.encode())


@app.websocket("/api/ws/control/{serial}")
async def control(websocket: WebSocket, serial: str) -> None:
    if not await _accept(websocket):
        return
    expected = os.environ.get("CONTROL_TOKEN", "")
    if not expected or not await _authenticate(websocket, expected):
        return await _close(websocket, FORBIDDEN, "Forbidden")
    if not await _check_device(websocket, serial):
        return
    if not await _take_slot(_controlling, serial):
        return await _close(websocket, BUSY, "Device is already being controlled")
    client = Control(serial)

    async def serve() -> None:
        await websocket.send_json({"type": "ready"})
        while True:
            try:
                raw = json.loads(await asyncio.wait_for(websocket.receive_text(), timeout=CONTROL_IDLE_TIMEOUT))
            except TimeoutError:
                return await _close(websocket, 1000, "idle timeout")
            except (json.JSONDecodeError, KeyError):
                await websocket.send_json({"type": "error", "seq": None, "error": "invalid JSON"})
                continue
            await websocket.send_json(await client.handle(raw))

    async def until_server_ends() -> None:  # 端末の再起動など。気づかないと、誰も入力しないまま端末を占有し続ける
        await client.closed()
        raise ConnectionError("scrcpy-server closed the control connection")

    try:
        await client.start()
        await _first(serve(), until_server_ends())
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("control channel error for %s", serial)
        await _close(websocket, FAILED, "control channel error")
    finally:
        try:
            await client.stop()
        finally:
            _controlling.discard(serial)  # 古い scrcpy を止めてから次の操作を受け付ける
