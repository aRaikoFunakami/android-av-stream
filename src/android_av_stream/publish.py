"""端末の画面と音を、端末が付けた時刻のまま 1 本にして RTSP で送る。

- 音は、映像とは別の scrcpy-server で取る。音が止まっても、映像を止めないため
- 画面が止まっている間は映像が届かない。最後の絵を 1 秒ごとに新しい時刻で送り直し、途中から受ける相手にも今の画面を渡す
- RTSP は、始めるときに音の有無を宣言する。後から音が取れるようになったら、送り直す
- 送り先の URL にはパスワードが入りうる。FFmpeg の例外の文には URL が入るので、ログにも応答にも出さない
"""

from __future__ import annotations

import asyncio
import io
import logging
import time
from collections.abc import Awaitable, Callable
from fractions import Fraction

import av

from .hub import GAP, Hub
from .scrcpy import Packet, Scrcpy
from .wire import Wire

logger = logging.getLogger(__name__)

AUDIO_OPTIONS = ["video=false", "audio=true", "control=false", "audio_source=playback", "audio_dup=true"]
AUDIO_START = 3.0  # 音が取れるかを待つ時間。過ぎたら映像だけで始める
AUDIO_LOST = 2.0  # 音は無音でも約 20 ms ごとに届く。これだけ来なければ、止まっている
AUDIO_ATTEMPTS = 3
RETRY_DELAY = 1.0
STILL = 0.5  # 映像がこれだけ来なければ、画面が止まったとみなす
REFRESH = 1.5  # 映像の更新を頼んでから、それに応えた絵が届き終わるまで（実測は最大 0.62 秒）
REPEAT = 1.0
# 送り直す絵に付ける時刻を、今よりこれだけ前にする。今にすると、撮影から届くまでの間の絵が、送り直した絵より前になる
REPEAT_BEHIND_US = 500_000
STEP_US = 100  # 続けて送る絵や音の、時刻の最小の差。RTP の目盛り（約 11 と 21）より粗くする。同じ時刻になると FFmpeg が断る
# 送った映像の時刻が、端末の今の時刻よりこれだけ先なら、端末の時計が止まっていた（眠り）とみなし、つなぎ直す。
# 届いた絵の 1 枚ずつの時刻では見ない。通信がつまって遅れて届いた絵と、見分けられない
CLOCK_BACK_US = 1_000_000
IO_TIMEOUT = 5.0
_US = Fraction(1, 1_000_000)


class _Output:
    """RTSP の 1 回の配信。時刻は端末の時計のまま渡す。メソッドは別のスレッドで動かす。"""

    def __init__(self, url: str, key: bytes, audio: bool, epoch_us: int) -> None:
        """key は、絵の大きさなどの見出しを含むキーフレーム。epoch_us は、端末の時刻 0 に当たる UNIX 時刻"""
        self._container = av.open(url, "w", format="rtsp", timeout=IO_TIMEOUT, options={
            "rtsp_transport": "tcp", "max_interleave_delta": "200000", "start_time_realtime": str(epoch_us)})
        try:
            with av.open(io.BytesIO(key), format="h264") as template:  # opaque: 圧縮器を探させない（LGPL の構成には無い）
                self._video = self._container.add_stream_from_template(template.streams.video[0], opaque=True)
            self._audio = self._container.add_mux_stream("opus", rate=48000) if audio else None
            self._container.start_encoding()
        except BaseException:
            self.close()
            raise

    @property
    def has_audio(self) -> bool:
        return self._audio is not None

    def send(self, packets: list[tuple[bool, Packet]]) -> None:
        for audio, p in packets:
            packet = av.Packet(p.data)
            packet.stream = self._audio if audio else self._video
            packet.time_base, packet.pts, packet.dts, packet.is_keyframe = _US, p.pts, p.pts, p.key
            self._container.mux(packet)

    def close(self) -> None:
        try:
            self._container.close()
        except (av.FFmpegError, OSError):  # 相手が先に切った
            pass


async def _in_thread(function: Callable, *args):
    """取り消されても、動いている処理が終わるのを待つ。待たないと、開いた接続を閉じる人がいなくなる。"""
    task = asyncio.ensure_future(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait([task])
        if not task.cancelled() and task.exception() is None and isinstance(task.result(), _Output):
            await asyncio.to_thread(task.result().close)
        raise


class Publisher:
    def __init__(self, hub: Hub, url: str, audio: bool, notify: Callable[[dict], Awaitable[None]],
                 audio_source: Callable[[], Scrcpy] | None = None) -> None:
        self._hub, self._url, self._notify = hub, url, notify
        self._audio_source = audio_source or (lambda: Scrcpy(hub.serial, "audio", AUDIO_OPTIONS))
        self._output: _Output | None = None
        self._wire: Wire | None = None
        self._lock = asyncio.Lock()  # 送る順番と、配信の入れ替え
        self._lost = asyncio.Event()
        self._audio_known = asyncio.Event()
        self._status = {"type": "status", "state": "connecting", "audio": "starting" if audio else "off", "reason": None,
                        "audio_reason": None}
        self._told: dict | None = None
        self._newest = -1  # 送った中で最後の、端末から届いた映像の時刻
        self._last = -1  # 今の配信で最後に送った映像の時刻（送り直しを含む）
        self._last_audio = -1
        self._picture: list[Packet] = []
        self._video_at = self._sent_at = time.monotonic()

    async def run(self) -> None:
        """取り消されるまで送り続ける。映像を続けられなくなったら StreamEnded。"""
        async with self._hub.subscribe() as subscription:
            jobs = [self._follow_video(subscription), self._keep_output(), self._repeat_still()]
            if self._status["audio"] != "off":
                jobs.append(self._follow_audio())
            tasks = [asyncio.create_task(job) for job in jobs]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.wait(tasks)
                await self._close()

    async def _close(self) -> None:
        output, self._output = self._output, None
        try:
            if output:
                await _in_thread(output.close)
        finally:
            if self._wire:
                await self._wire.stop()

    def _gop(self) -> list[Packet]:
        """今の画面。scrcpy を起動し直している間は、その前の画面。送るのをやめると、中継が配信を切る。"""
        self._picture = self._hub.gop or self._picture
        return self._picture

    async def _tell(self, **changes) -> None:
        self._status.update(changes)
        if self._status != self._told:
            self._told = dict(self._status)
            await self._notify(self._told)

    async def _follow_video(self, subscription) -> None:
        async for packet in subscription:
            if packet is GAP:
                continue
            self._video_at = time.monotonic()
            async with self._lock:
                if packet.pts <= self._newest:  # 配信を始めたときに、もう送った
                    continue
                if self._output:
                    self._newest = packet.pts
                    await self._send([(False, packet)])

    async def _send(self, packets: list[tuple[bool, Packet]]) -> None:
        """_lock を持って呼ぶ。失敗したら配信を終え、_keep_output につなぎ直させる。"""
        ready = []
        for audio, packet in packets:
            if audio:
                at = self._last_audio = max(packet.pts, self._last_audio + STEP_US)
            else:
                at = self._last = max(packet.pts, self._last + STEP_US)
                self._sent_at = time.monotonic()
            packet = Packet(at, packet.key, packet.data)
            ready.append((audio, packet))
        try:
            await _in_thread(self._output.send, ready)
        except (av.FFmpegError, OSError) as e:
            logger.warning("publishing %s stopped: %s", self._hub.serial, type(e).__name__)
            await self._drop()

    async def _drop(self) -> None:
        self._lost.set()
        await self._close()

    async def _keep_output(self) -> None:
        if self._status["audio"] != "off":
            try:
                await asyncio.wait_for(self._audio_known.wait(), timeout=AUDIO_START)
            except TimeoutError:
                pass
        await self._tell()
        while True:
            gop = self._gop()
            if not gop:
                await asyncio.sleep(0.1)
                continue
            self._lost.clear()
            try:
                epoch = round(time.time() * 1e6) - self._hub.clock.now(time.monotonic())
                self._wire = Wire(self._url)
                output = await _in_thread(_Output, await self._wire.start(), gop[0].data, self._status["audio"] == "on", epoch)
            except (av.FFmpegError, OSError) as e:
                await self._close()
                await self._tell(state="connecting", reason=f"could not connect to the RTSP server ({type(e).__name__})")
                await asyncio.sleep(RETRY_DELAY)
                continue
            async with self._lock:
                self._output, self._last, self._last_audio = output, -1, -1
                await self._send_picture()
            if self._output:
                logger.info("publishing %s (audio=%s)", self._hub.serial, output.has_audio)
                await self._tell(state="publishing", reason=None)
            await self._lost.wait()
            await self._tell(state="connecting")
            await asyncio.sleep(0.2)  # 中継が前の配信を片付けるのを待つ

    def _ahead(self) -> bool:
        return self._last >= 0 and self._last > self._hub.clock.now(time.monotonic()) + CLOCK_BACK_US

    async def _send_picture(self) -> None:
        """今の画面を、今の時刻で送る。最後のキーフレームからの分を、1 つの時刻に詰める。_lock を持って呼ぶ。"""
        gop = self._gop()
        self._newest = gop[-1].pts
        at = max(self._hub.clock.now(time.monotonic()) - REPEAT_BEHIND_US, self._last + STEP_US)
        await self._send([(False, Packet(at + i * STEP_US, p.key, p.data)) for i, p in enumerate(gop)])

    async def _repeat_still(self) -> None:
        """画面が止まったら映像の更新を頼み、届いた絵を送り直し続ける。更新しないと、止まる前の絵から送ることになる。"""
        asked = float("-inf")
        asks = 0  # 止まってから頼んだ回数
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            self._gop()
            if self._ahead():
                async with self._lock:
                    if self._output and self._ahead():
                        logger.warning("the clock of %s stopped for a while. reconnecting", self._hub.serial)
                        await self._drop()
            if self._video_at > asked + REFRESH or (self._video_at > asked and self._hub.stalled):
                asks = 0  # また動いた。または、止まって長い。映像がまだ来るかを確かめる
            if now - self._video_at < STILL:
                continue
            # 頼んだ直後に動いていたら、動く前の絵が残っている。絵が 1 枚になるまで頼み直す（1 枚にならない端末もありうるので 3 回まで）
            # 映像が届き始める前に頼んでも、更新されない
            if self._hub.gop and (asks == 0 or (asks < 3 and now > asked + REFRESH and len(self._hub.gop) > 1)):
                asked, asks = now, asks + 1
                await self._hub.refresh()
            elif self._hub.gop and self._video_at < asked < now - REFRESH:  # 頼んでも来ない。scrcpy の映像だけが止まっているかもしれない
                self._hub.restart_if_stalled()
            if now - self._sent_at >= REPEAT:
                async with self._lock:
                    if self._output:
                        await self._send_picture()

    async def _follow_audio(self) -> None:
        failures = 0
        while failures < AUDIO_ATTEMPTS:
            source = self._audio_source()
            reason = None
            try:
                await source.start()
                packets = source.packets(audio=True)
                while True:
                    packet = await asyncio.wait_for(anext(packets), timeout=AUDIO_LOST)
                    self._hub.clock.seen(packet.pts, time.monotonic())
                    if self._status["audio"] != "on":
                        failures = 0
                        await self._tell(audio="on", audio_reason=None)
                        self._audio_known.set()
                    async with self._lock:
                        if self._output and self._output.has_audio:
                            await self._send([(True, packet)])
                        elif self._output:  # 音なしで始めた後に、取れるようになった
                            await self._drop()
            except TimeoutError:
                reason = f"no audio for {AUDIO_LOST:g}s"
            except StopAsyncIteration:
                reason = source.log or "scrcpy-server closed the audio"
            except (OSError, RuntimeError, ValueError) as e:
                reason = str(e)
            finally:
                await source.stop()
            failures += 1
            logger.warning("audio on %s stopped (%d/%d): %s", self._hub.serial, failures, AUDIO_ATTEMPTS, reason)
            self._audio_known.set()
            await self._tell(audio="starting" if failures < AUDIO_ATTEMPTS else "unavailable", audio_reason=reason[-200:])
            await asyncio.sleep(RETRY_DELAY)
        await asyncio.Event().wait()  # 音はあきらめる。映像は続ける
