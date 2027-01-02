"""端末 1 台の映像を 1 つの scrcpy から取り、複数の受け手に配る。

scrcpy が落ちたときと、映像が来なくなって入れ替えを頼まれたときは、受け手を切らずに scrcpy だけを起動し直す。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from .scrcpy import DeviceNotFound, Packet, Scrcpy, _finish, require_device

logger = logging.getLogger(__name__)

IDLE_TIMEOUT = float(os.environ.get("STREAM_IDLE_TIMEOUT_SEC", "5"))  # 受け手がいなくなってから scrcpy を止めるまで
MAX_ATTEMPTS = 5  # 1 コマも届かないまま、続けて失敗してよい回数
RETRY_DELAY = 1.0
MAX_BACKLOG = 200  # 受け手 1 人に溜めるコマ数。30fps で約 6 秒
# これだけ映像が来なければ、止まったとみなす。画面が動かない間も映像は来ないので、見張って入れ替えることはしない
STALL_TIMEOUT = 60.0
MAX_GOP_BYTES = 32 * 1024 * 1024  # キーフレームの間隔の指定を守らない端末で、メモリを使い切らない

VIDEO_OPTIONS = [
    "audio=false", "control=true", "clipboard_autosync=false", "power_on=false",
    "max_size=1080", "max_fps=30", "video_bit_rate=4000000",
    "video_codec_options=i-frame-interval=1,prepend-header-to-sync-frames=1",
]

GAP = Packet(0, False, b"")  # 映像が途切れた印。これより前の絵は、今の画面とは限らない


class StreamEnded(ConnectionError):
    """端末の映像を続けられない。"""


class Clock:
    """端末の今の時刻（マイクロ秒）。「届いた時刻 − 撮った時刻」の、直近の最小の差から求める。"""

    WINDOW = 5.0  # 端末が眠ると端末の時計だけが止まるので、古い差を使い続けない

    def __init__(self) -> None:
        self._least = [float("inf")] * 2  # 1 つ前の窓と、今の窓の最小
        self._turned = 0.0

    def restart(self, pts: int, now: float) -> None:
        """端末の時計が戻ったとき。前の差を忘れる"""
        self._least, self._turned = [float("inf")] * 2, now
        self.seen(pts, now)

    def seen(self, pts: int, now: float) -> None:
        if now - self._turned > self.WINDOW:
            self._least, self._turned = [self._least[1], float("inf")], now
        self._least[1] = min(self._least[1], now * 1e6 - pts)

    def now(self, now: float) -> int:
        return round(now * 1e6 - min(self._least))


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
        self._swap = asyncio.Event()  # 今の scrcpy をやめて起動し直す合図
        self._fresh = asyncio.Event()  # 今の scrcpy からキーフレームが届いた
        self._failures = 0  # 1 コマも届かないまま、続けて失敗した回数
        self._last_packet = 0.0
        self.clock = Clock()
        self._current: Scrcpy | None = None  # 映像を受け取っている scrcpy

    @property
    def gop(self) -> list[Packet]:
        """最後のキーフレームから今までのコマ。復号すると今の画面になる。"""
        return list(self._gop)

    async def refresh(self) -> None:
        """今の画面のキーフレームを頼む。届いた絵は、ふつうの映像として配る。"""
        if self._current:
            try:
                await self._current.refresh()
            except OSError as e:  # 映像のほうでも気づき、起動し直す
                logger.debug("could not refresh %s: %s", self.serial, e)

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[Subscription]:
        async with self._lock:
            if self._idle:
                self._idle.cancel()
                self._idle = None
            if self._task and self._task.cancelling():  # 止めている途中。終わってから起動し直す
                await asyncio.wait([self._task])
            if self._task is None or self._task.done():
                self._last_packet = asyncio.get_running_loop().time()  # 前の配信の時刻で、止まっていると見ない
                self._task = asyncio.create_task(self._run(), name=f"hub-{self.serial}")
            else:
                self.restart_if_stalled()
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

    @property
    def running(self) -> bool:
        return bool(self._task) and not self._task.done() and not self._task.cancelling()

    def restart_if_stalled(self) -> bool:
        """映像が長く来ていなければ、scrcpy を入れ替える。画面が動かないだけのこともあるが、見分けられない。"""
        if not self.running or self._swap.is_set():
            return False
        silent = asyncio.get_running_loop().time() - self._last_packet
        if silent < STALL_TIMEOUT:
            return False
        logger.warning("no video from %s for %.0fs. restarting scrcpy-server", self.serial, silent)
        self._request_swap()
        return True

    async def restart(self, timeout: float) -> bool:
        """scrcpy を入れ替え、新しいキーフレームを待つ。受け手は切らない。timeout までに届かなければ False。"""
        if not self.running:
            return False
        self._request_swap()
        arrived = asyncio.create_task(self._fresh.wait())
        try:  # 配信が終わったら（受け手がいなくなった、あきらめた）、待つのをやめる
            await asyncio.wait([arrived, self._task], timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            return arrived.done()
        finally:
            arrived.cancel()

    def swap_source(self) -> None:
        """更新を頼んでも映像が来ない。scrcpy の映像だけが止まっているので、入れ替える。"""
        logger.warning("%s did not answer a refresh. restarting scrcpy-server", self.serial)
        self._request_swap()

    def _request_swap(self) -> None:
        self._gop, self._gop_bytes = [], 0  # 入れ替えが終わる前につないだ人に、古い絵を渡さない
        self._fresh.clear()
        self._swap.set()

    async def _read(self, source: Scrcpy) -> None:
        try:
            await source.start()
            self._current = source
            self.clock = Clock()  # 前の映像の後に、端末が再起動していることがある
            logger.info("video started on %s", self.serial)
            async for packet in source.packets():
                self._failures = 0
                self._last_packet = asyncio.get_running_loop().time()
                self.clock.seen(packet.pts, time.monotonic())
                if packet.key and not self._swap.is_set():  # 入れ替えを頼まれた後の絵は、やめる方の scrcpy のもの
                    self._fresh.set()
                self._publish(packet)
        finally:  # ここで配る。_run に戻ってからだと、その間に受け手が途切れる前の絵を読む
            self._current = None
            self._publish(GAP)

    async def _run(self) -> None:
        """scrcpy を動かし続ける。落ちたら起動し直し、続けて失敗したら受け手に伝えて終わる。"""
        error = "stopped"
        self._failures = 0
        try:
            while True:
                source = self._source()
                self._swap.clear()
                self._last_packet = asyncio.get_running_loop().time()  # 起動の時間を、止まっていた時間に数えない
                swapped = False
                reading = asyncio.create_task(self._read(source))
                swap = asyncio.create_task(self._swap.wait())
                try:
                    try:
                        await asyncio.wait([reading, swap], return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        reading.cancel()
                        swap.cancel()
                        # 続けて取り消されても待つ。待たないと、起動の後始末と下の stop が同時に走り、close が後始末の前に返る
                        await _finish(asyncio.wait([reading, swap]))
                    swapped = self._swap.is_set()
                    failure = None if reading.cancelled() else reading.exception()
                    if failure and not swapped:
                        raise failure
                    error = f"scrcpy-server on {self.serial} closed the stream: {source.log}"
                except (OSError, RuntimeError, ValueError) as e:
                    error = str(e)
                finally:
                    await source.stop()
                if swapped:  # 頼まれた入れ替えは、失敗に数えない
                    logger.info("video on %s is being restarted on request", self.serial)
                    continue
                self._failures += 1
                failures = self._failures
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
