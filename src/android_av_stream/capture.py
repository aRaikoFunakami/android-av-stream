"""映像を復号し続けて最新の 1 枚を持ち、頼まれたら JPEG にする。"""

from __future__ import annotations

import asyncio
import logging
from fractions import Fraction

import av
from av.codec.context import Flags
from av.video.reformatter import ColorRange, Colorspace

from .hub import GAP, StreamEnded, Subscription

logger = logging.getLogger(__name__)


def encode_jpeg(frame: av.VideoFrame, quality: int) -> bytes:
    """quality は 1（粗い）〜 100（きれい）。FFmpeg の 31 〜 2 に直す。"""
    scale = round(31 - (quality - 1) * 29 / 99)
    # JPEG は全範囲の BT.601。端末の映像は多くが狭い範囲の BT.709 なので、そのまま詰めると色がずれる
    image = frame.reformat(format="yuvj420p", dst_colorspace=Colorspace.ITU601, dst_color_range=ColorRange.JPEG)
    image.pts = 0
    encoder = av.CodecContext.create("mjpeg", "w")
    encoder.width, encoder.height, encoder.pix_fmt = image.width, image.height, "yuvj420p"
    encoder.time_base = Fraction(1, 30)
    encoder.options = {"qmin": str(scale), "qmax": str(scale)}
    return b"".join(bytes(p) for p in [*encoder.encode(image), *encoder.encode(None)])


class Capture:
    def __init__(self) -> None:
        self._frame: av.VideoFrame | None = None
        self._count = 0
        self._error: str | None = None
        self._changed = asyncio.Condition()
        self._decoder = av.CodecContext.create("h264", "r")
        self._decoder.thread_type = "SLICE"  # FRAME は、並列の数だけ絵が遅れて出る
        self._decoder.flags |= Flags.low_delay  # 並べ替えのために絵を溜めない。溜めると、画面が止まった直前の絵が出てこない

    def _decode(self, data: bytes) -> av.VideoFrame | None:
        try:
            frames = self._decoder.decode(av.Packet(data))
        except av.FFmpegError as e:  # 壊れたコマ。次のキーフレームで直る
            logger.warning("could not decode a frame: %s", e)
            return None
        return frames[-1] if frames else None

    async def run(self, subscription: Subscription) -> None:
        """映像が終わるまで復号する。"""
        latest, caught_up = None, False
        try:
            async for packet in subscription:
                if packet is GAP:
                    latest, caught_up = None, False
                else:
                    frame = await asyncio.to_thread(self._decode, packet.data)
                    if frame is None and caught_up:
                        continue
                    latest = frame or latest
                    # つないだ時に溜まっていた分は古い絵。追いつくまで見せない
                    caught_up = caught_up or not subscription.pending
                    if latest is None or not caught_up:
                        continue
                async with self._changed:
                    self._frame = latest
                    self._count += latest is not None
                    self._changed.notify_all()
        except StreamEnded as e:
            async with self._changed:
                self._frame, self._error = None, str(e)
                self._changed.notify_all()

    async def jpeg(self, quality: int, *, new: bool, timeout: float) -> tuple[bytes, int, int]:
        """最新の 1 枚。new のときは次の 1 枚を待ち、来なければ（画面が止まっている）今の 1 枚を返す。"""
        async with self._changed:
            seen = self._count if new and self._frame else -1
            try:
                async with asyncio.timeout(timeout):
                    await self._changed.wait_for(lambda: self._error or (self._frame and self._count > seen))
            except TimeoutError:
                if self._frame is None:
                    raise
            if self._error:
                raise StreamEnded(self._error)
            frame = self._frame
        return await asyncio.to_thread(encode_jpeg, frame, quality), frame.width, frame.height
