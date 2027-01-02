"""端末で scrcpy-server を動かし、時刻付きのパケットを読む。

起動と後始末で守ること（どれも実際の不具合から決まった）:
- ソケットの名前（scid）を接続ごとに変える。固定すると、端末に残った別の scrcpy-server とぶつかって起動できなくなる
- adb forward は、端末側の準備ができる前でも接続を受け付けてすぐ閉じる。つながっただけで準備完了とせず、最初の 1 バイトを待つ
- 手元の adb を止めても端末側の scrcpy-server は残るので、自分の scid を指定して止める
- 消す forward は自分のものだけ。--remove-all は同じ adb サーバーを使う他のプログラムを壊す
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import struct
from collections import deque
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass

logger = logging.getLogger(__name__)

VERSION = "5.2"
ADB_TIMEOUT = 15.0
CONNECT_TIMEOUT = 8.0
MAX_PACKET = 64 * 1024 * 1024  # これより長い見出しは、読む位置がずれている
_SESSION, _CONFIG, _KEY = 1 << 63, 1 << 62, 1 << 61


@dataclass(frozen=True, slots=True)
class Packet:
    """圧縮された 1 コマ。pts は端末の時計（マイクロ秒）。映像で key のときは SPS / PPS も data に入っている。"""

    pts: int
    key: bool
    data: bytes


class DeviceNotFound(RuntimeError):
    """adb から見て、端末が無いか、使える状態でない。"""


async def adb(serial: str, *args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        "adb", "-s", serial, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=ADB_TIMEOUT)
    except TimeoutError:
        raise RuntimeError(f"adb {' '.join(args[:2])} timed out") from None
    finally:
        if proc.returncode is None:  # 時間切れ・取り消しでも子プロセスを残さない
            proc.kill()
            await proc.wait()
    if proc.returncode:
        message = err.decode(errors="replace").strip()
        if re.search(r"device .*not found|device offline|device unauthorized", message):
            raise DeviceNotFound(message)
        raise RuntimeError(f"adb {' '.join(args[:2])} failed: {message}")
    return out.decode(errors="replace")


async def require_device(serial: str) -> None:
    """端末が使える状態でなければ DeviceNotFound。adb サーバーにつながらないときは RuntimeError。"""
    state = (await adb(serial, "get-state")).strip()
    if state != "device":
        raise DeviceNotFound(f"device {serial} is {state}")
    # adb は「model:…」やポートの省略でも端末を選べる。同じ端末が別の名前で二重に使われないよう、正式な名前だけを通す
    if (await adb(serial, "get-serialno")).strip() != serial:
        raise DeviceNotFound(f"{serial} is not a serial shown by adb devices")


def split_nals(data: bytes) -> list[bytes]:
    """Annex-B の 1 コマを NAL に分ける。開始の印は 4 バイトにそろえる。"""
    starts = [m.end() for m in re.finditer(b"\x00\x00\x01", data)]
    ends = [s - 3 for s in starts[1:]] + [len(data)]
    # NAL の末尾は 0 にならない（H.264 の規格）。次の開始の印が 4 バイトのときの 1 バイト目を落とす
    return [b"\x00\x00\x00\x01" + data[s:e].rstrip(b"\x00") for s, e in zip(starts, ends)]


async def _finish(coroutine: Coroutine) -> None:
    """取り消されても最後まで行い、それから取り消しに従う。"""
    task = asyncio.create_task(coroutine)
    cancelled = None
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError as e:
            cancelled = e
    if cancelled:
        raise cancelled
    task.result()


class Scrcpy:
    """端末で動く scrcpy-server 1 つと、そのソケット 1 本。

    role は端末に置くファイルの名前。映像と操作は同時に push されるので、同じファイルに書き合わないように分ける。
    """

    def __init__(self, serial: str, role: str, options: list[str]) -> None:
        self.serial, self.options = serial, options
        self.scid = f"{secrets.randbits(31):08x}"
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._control: asyncio.StreamWriter | None = None  # 映像の更新を頼む口（映像用で control=true のときだけ）
        self._jar = f"/data/local/tmp/android-av-stream-{role}.jar"
        self._port: int | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._log_task: asyncio.Task | None = None
        self._log: deque[str] = deque(maxlen=10)

    async def start(self) -> None:
        try:
            await adb(self.serial, "push", os.environ.get("SCRCPY_SERVER_JAR", "/app/scrcpy-server.jar"), self._jar)
            await _finish(self._forward())  # 途中でやめると、番号が分からないまま forward だけが残る
            self._process = await asyncio.create_subprocess_exec(
                "adb", "-s", self.serial, "shell",
                f"CLASSPATH={self._jar}", "app_process", "/", "com.genymobile.scrcpy.Server", VERSION,
                f"scid={self.scid}", "tunnel_forward=true", "send_device_meta=false", "cleanup=false", *self.options,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            self._log_task = asyncio.create_task(self._read_log(self._process.stdout))
            try:
                await asyncio.wait_for(self._connect(), timeout=CONNECT_TIMEOUT)
            except TimeoutError:
                raise ConnectionError(f"scrcpy-server did not respond within {CONNECT_TIMEOUT}s: {self.log}") from None
        except BaseException:  # 取り消されたときも、端末とホストに残さない
            await self.stop()
            raise

    async def _forward(self) -> None:
        # ポートは adb サーバーに選ばせる。adb サーバーは別のホストで動くので、こちらの空きポートは当てにならない
        self._port = int(await adb(self.serial, "forward", "tcp:0", f"localabstract:scrcpy_{self.scid}"))

    @property
    def log(self) -> str:
        return " / ".join(self._log)

    async def _read_log(self, stream: asyncio.StreamReader) -> None:
        """scrcpy-server の出力を読み続ける。読まないと、出力が詰まったときに scrcpy-server ごと止まる。"""
        async for line in stream:
            self._log.append(line.decode(errors="replace").strip())
            logger.debug("scrcpy %s: %s", self.serial, self._log[-1])

    async def _connect(self) -> None:
        host = os.environ.get("SCRCPY_CONNECT_HOST", "localhost")
        while True:
            if self._process.returncode is not None:
                await self._log_task
                raise ConnectionError(f"scrcpy-server exited: {self.log}")
            writer = None
            try:
                reader, writer = await asyncio.open_connection(host, self._port)
                await reader.readexactly(1)
                self.reader, self.writer = reader, writer
                if "video=false" not in self.options and "control=true" in self.options:
                    self._control = (await asyncio.open_connection(host, self._port))[1]
                return
            except (OSError, asyncio.IncompleteReadError):
                await asyncio.sleep(0.2)
            finally:
                if writer and self.writer is not writer:
                    writer.close()

    async def refresh(self) -> None:
        """今の画面のキーフレームを頼む。画面が止まっていても届く。"""
        if self._control:
            self._control.write(b"\x11")  # RESET_VIDEO
            await self._control.drain()

    async def packets(self, audio: bool = False) -> AsyncIterator[Packet]:
        """映像か音のパケットを読む。scrcpy-server が終わったら、ただ終わる。"""
        try:
            codec = int.from_bytes(await self.reader.readexactly(4))
            if audio and codec <= 1:  # コーデックの番号の代わりに 0 か 1 が来る
                raise RuntimeError(f"the device does not provide audio: {self.log}")
            config = b""
            while True:
                flags, size = struct.unpack(">QI", await self.reader.readexactly(12))
                if flags & _SESSION:  # 圧縮を始め直した印。中身は幅と高さだけで、data は続かない。大きさは SPS にもある
                    continue
                if size > MAX_PACKET:
                    raise ConnectionError(f"broken packet header (size={size})")
                data = await self.reader.readexactly(size)
                if flags & _CONFIG:
                    config = data
                    continue
                if audio:
                    yield Packet(flags & (_KEY - 1), True, data)
                    continue
                key = bool(flags & _KEY)
                # SPS / PPS を自分で付ける端末と、付けない端末がある
                if key and not any(nal[4] & 0x1F == 7 for nal in split_nals(data)):
                    data = config + data
                yield Packet(flags & (_KEY - 1), key, data)
        except (asyncio.IncompleteReadError, ConnectionResetError):
            return

    async def stop(self) -> None:
        """取り消されても、片付けは最後まで行う（端末に scrcpy-server を、adb に forward を残さない）。"""
        await _finish(self._stop())

    async def _stop(self) -> None:
        if self._control:
            self._control.close()
            self._control = None
        if self.writer:
            self.writer.close()
            try:  # 送り残し（クリップボードの消去など）を出し切ってから、端末側を止める
                await asyncio.wait_for(self.writer.wait_closed(), timeout=3)
            except (TimeoutError, OSError):
                pass
            self.writer = None
        if self._process:
            await self._end_process(self._process)
            self._process = None
            await asyncio.gather(self._log_task, return_exceptions=True)
            # [s] は、この pkill を実行するシェル自身に一致させないため
            await self._cleanup("shell", f"pkill -f [s]cid={self.scid} || true")
        if self._port is not None:
            await self._cleanup("forward", "--remove", f"tcp:{self._port}")
            self._port = None

    @staticmethod
    async def _end_process(process: asyncio.subprocess.Process) -> None:
        # 接続を閉じると scrcpy-server は自分で終わる。先に止めると、最後に送った操作が処理されない
        for stop, timeout in ((None, 1), (process.terminate, 3), (process.kill, None)):
            try:
                if stop:
                    stop()
                await asyncio.wait_for(process.wait(), timeout=timeout)
                return
            except ProcessLookupError:
                return
            except TimeoutError:
                continue

    async def _cleanup(self, *args: str) -> None:
        try:
            await adb(self.serial, *args)
        except (OSError, RuntimeError) as e:  # 端末が抜けた後など。片付ける相手がいない
            logger.warning("cleanup on %s failed: %s", self.serial, e)
