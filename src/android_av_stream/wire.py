"""FFmpeg の RTSP の送信と送り先の間に入り、FFmpeg だけではできない 3 つを補う。

- FFmpeg は時刻の通知（RTCP の Sender Report）を最初の RTP より先に送り、次は 5 秒以上、かつ一定の量を送った後になる。
  MediaMTX は、RTP がまだ 1 つも来ていない相手の通知を捨てるので、その間の映像と音も捨てる（音が無音だと 30 秒を超える）。
  最初の RTP の写しを 1 つ先に渡し、通知が捨てられないようにする
- 音は、中身を復号せずに送るので、FFmpeg は声道の数を宣言せず、モノラルと扱われる。ステレオと宣言する
- FFmpeg の書き込みには期限がない。送り先が読まなくなったら、ここで接続を切って終わらせる
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from urllib.parse import urlsplit, urlunsplit

TIMEOUT = 5.0  # 送り先へつなぐのと、書くのを待つ時間
_SENDER_REPORT = 200
_LENGTH = re.compile(rb"(?i)\r\ncontent-length: *(\d+)")
_OPUS = re.compile(rb"a=rtpmap:(\d+) opus/48000/2\r\n")


class Wire:
    """RTSP の 1 本の接続。FFmpeg には、start が返す手元の URL を渡す。"""

    def __init__(self, url: str) -> None:
        self._url = urlsplit(url)
        self._server: asyncio.Server | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        user, at, _ = self._url.netloc.rpartition("@")
        return urlunsplit(self._url._replace(netloc=f"{user}{at}127.0.0.1:{port}"))

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        if self._task:
            self._task.cancel()
            await asyncio.wait([self._task])

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._server.close()  # 受けるのは FFmpeg の 1 本だけ
        self._task = asyncio.current_task()
        remote = None
        try:
            async with asyncio.timeout(TIMEOUT):
                from_remote, remote = await asyncio.open_connection(self._url.hostname, self._url.port or 554)
            ways = [asyncio.create_task(self._send(reader, remote)), asyncio.create_task(self._copy(from_remote, writer))]
            try:
                await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for way in ways:
                    way.cancel()
                await asyncio.gather(*ways, return_exceptions=True)
            with contextlib.suppress(OSError, TimeoutError):
                async with asyncio.timeout(1):  # 終わりの挨拶まで届ける
                    await remote.drain()
                    remote.close()
                    await remote.wait_closed()
        except (OSError, TimeoutError):
            pass  # FFmpeg には、接続が切れたことで伝わる
        finally:
            for side in (writer, remote):
                if side:
                    side.transport.abort()

    async def _copy(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()

    async def _send(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        reports: dict[int, bytes | None] = {}  # RTP の番号 → 待たせている最初の通知（渡した後は None）
        with contextlib.suppress(asyncio.IncompleteReadError):
            while True:
                head = await reader.readexactly(4)
                if head[0] != 0x24:  # RTSP の要求。$ で始まるものが、RTP か RTCP
                    data = head + await reader.readuntil(b"\r\n\r\n")
                    if length := _LENGTH.search(data):
                        body = _OPUS.sub(rb"\g<0>a=fmtp:\1 sprop-stereo=1\r\n", await reader.readexactly(int(length[1])))
                        data = data[:length.start(1)] + str(len(body)).encode() + data[length.end(1):] + body
                else:
                    channel, body = head[1], await reader.readexactly(int.from_bytes(head[2:], "big"))
                    data = head + body
                    if channel % 2 and channel - 1 not in reports and body[1] == _SENDER_REPORT:
                        reports[channel - 1] = data
                        continue
                    if report := reports.get(channel):
                        reports[channel] = None
                        before = (int.from_bytes(body[2:4], "big") - 1) % 65536
                        data = head + body[:2] + before.to_bytes(2, "big") + body[4:] + report + data
                writer.write(data)
                async with asyncio.timeout(TIMEOUT):
                    await writer.drain()
