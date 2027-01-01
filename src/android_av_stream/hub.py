"""端末 1 台の映像を 1 つの scrcpy から取り、複数の受け手に配る。"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from .scrcpy import DeviceNotFound, Packet, Scrcpy, require_device

logger = logging.getLogger(__name__)

IDLE_TIMEOUT = float(os.environ.get("STREAM_IDLE_TIMEOUT_SEC", "5"))  # 受け手がいなくなってから scrcpy を止めるまで
MAX_ATTEMPTS = 5  # 1 コマも届かないまま、続けて失敗してよい回数
RETRY_DELAY = 1.0
MAX_BACKLOG = 200  # 受け手 1 人に溜めるコマ数。30fps で約 6 秒
MAX_GOP_BYTES = 32 * 1024 * 1024  # キーフレームの間隔の指定を守らない端末で、メモリを使い切らない

VIDEO_OPTIONS = [
    "audio=false", "control=false", "max_size=1080", "max_fps=30", "video_bit_rate=4000000",
    "video_codec_options=i-frame-interval=1,prepend-header-to-sync-frames=1",
]

GAP = Packet(0, False, b"")  # 映像が途切れた印。これより前の絵は、今の画面とは限らない


class StreamEnded(ConnectionError):
    """端末の映像を続けられない。"""


class Subscription:
    """受け手 1 人分の待ち行列。追いつけないときは、最後のキーフレームから送り直す。"""

    def __init__(self, gop: list[Packet]) -> None:
        self._ready = asyncio.Event()
        self._error: str | None = None
        self._restart(gop)

    def _restart(self, gop: list[Packet]) -> None:
        self._queue = deque(gop)
        self._limit = len(gop) + MAX_BACKLOG
        self._wait_key = not gop

    @property
    def pending(self) -> bool:
        return bool(self._queue)

    def put(self, packet: Packet, gop: list[Packet]) -> None:
        """gop は、packet までを含む、最後のキーフレームからのコマ。"""
        if packet is GAP:
            self._restart([])
        else:
            if len(self._queue) >= self._limit:  # 捨てるだけだと、そこで画面が止まったときに最後の絵が届かない
                self._restart(gop)
                return
            if self._wait_key and not packet.key:
                return
            self._wait_key = False
        self._queue.append(packet)
        self._ready.set()

    def end(self, error: str) -> None:
        self._error = error
        self._ready.set()

    async def __aiter__(self) -> AsyncIterator[Packet]:
        while True:
            while self._queue:
                yield self._queue.popleft()
            if self._error is not None:
                raise StreamEnded(self._error)
            self._ready.clear()
            await self._ready.wait()


class Hub:
    def __init__(self, serial: str, source: Callable[[], Scrcpy] | None = None) -> None:
        self.serial = serial
        self._source = source or (lambda: Scrcpy(serial, "video", VIDEO_OPTIONS))
        self._subscriptions: set[Subscription] = set()
        self._gop: list[Packet] = []  # 最後のキーフレームから今まで。途中から見る人に最初に渡す
        self._gop_bytes = 0
        self._task: asyncio.Task | None = None
        self._idle: asyncio.TimerHandle | None = None
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[Subscription]:
        async with self._lock:
            if self._idle:
                self._idle.cancel()
                self._idle = None
            if self._task and self._task.cancelling():  # 止めている途中。終わってから起動し直す
                await asyncio.wait([self._task])
            if self._task is None or self._task.done():
                self._task = asyncio.create_task(self._run(), name=f"hub-{self.serial}")
            subscription = Subscription(self._gop)
            self._subscriptions.add(subscription)
        try:
            yield subscription
        finally:
            self._subscriptions.discard(subscription)
            if not self._subscriptions and self._task and not self._task.done():
                self._idle = asyncio.get_running_loop().call_later(IDLE_TIMEOUT, self._task.cancel)

    async def close(self) -> None:
        if self._idle:
            self._idle.cancel()
        if self._task:
            self._task.cancel()
            await asyncio.wait([self._task])

    async def _run(self) -> None:
        """scrcpy を動かし続ける。落ちたら起動し直し、続けて失敗したら受け手に伝えて終わる。"""
        failures, error = 0, "stopped"
        try:
            while True:
                source = self._source()
                try:
                    await source.start()
                    logger.info("video started on %s", self.serial)
                    async for packet in source.packets():
                        failures = 0
                        self._publish(packet)
                    error = f"scrcpy-server on {self.serial} closed the stream: {source.log}"
                except (OSError, RuntimeError, ValueError) as e:
                    error = str(e)
                finally:
                    self._publish(GAP)
                    await source.stop()
                failures += 1
                logger.warning("video on %s stopped (%d/%d): %s", self.serial, failures, MAX_ATTEMPTS, error)
                if failures >= MAX_ATTEMPTS:
                    return
                try:
                    await require_device(self.serial)
                except DeviceNotFound as e:
                    error = str(e)
                    return
                except RuntimeError as e:  # adb サーバーの一時的な失敗。上の回数の中で待つ
                    error = str(e)
                await asyncio.sleep(RETRY_DELAY)
        finally:
            self._gop, self._gop_bytes = [], 0
            for subscription in self._subscriptions:
                subscription.end(error)

    def _publish(self, packet: Packet) -> None:
        if packet.key:
            self._gop, self._gop_bytes = [packet], len(packet.data)
        elif packet is GAP or self._gop_bytes > MAX_GOP_BYTES:
            self._gop, self._gop_bytes = [], 0
        elif self._gop:
            self._gop.append(packet)
            self._gop_bytes += len(packet.data)
        for subscription in self._subscriptions:
            subscription.put(packet, self._gop)
