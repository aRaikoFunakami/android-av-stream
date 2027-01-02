"""複数の受け手への配り方。"""

import asyncio

import pytest

from android_av_stream import hub as hub_module
from android_av_stream.hub import GAP, MAX_BACKLOG, Hub, StreamEnded
from android_av_stream.scrcpy import Packet


def key(pts):
    return Packet(pts, True, b"k")


def delta(pts):
    return Packet(pts, False, b"d")


class Source:
    """中身を決めて流す、scrcpy の代わり。end が None なら流し終えても閉じない。"""

    log = "fake"

    def __init__(self, items=(), end=None, error=None):
        self.items, self.error, self.stopped = list(items), error, False
        self.more = asyncio.Queue()
        if end is not None:
            self.more.put_nowait(None)

    async def start(self):
        if self.error:
            raise self.error

    async def packets(self):
        for p in self.items:
            yield p
        while (p := await self.more.get()) is not None:
            yield p

    async def stop(self):
        self.stopped = True


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    async def present(serial):
        pass

    monkeypatch.setattr(hub_module, "require_device", present)
    monkeypatch.setattr(hub_module, "RETRY_DELAY", 0)
    monkeypatch.setattr(hub_module, "IDLE_TIMEOUT", 0.05)


async def take(subscription, n):
    got = []
    async with asyncio.timeout(2):
        async for p in subscription:
            got.append(p)
            if len(got) == n:
                return got


async def test_late_joiner_starts_from_the_last_keyframe():
    source = Source([key(1), delta(2), key(3), delta(4)])
    hub = Hub("s", lambda: source)
    async with hub.subscribe() as a:
        assert [p.pts for p in await take(a, 4)] == [1, 2, 3, 4]
        async with hub.subscribe() as b:
            source.more.put_nowait(delta(5))
            assert [p.pts for p in await take(b, 3)] == [3, 4, 5]
    await hub.close()


async def test_slow_reader_restarts_from_the_last_keyframe():
    """途中のコマだけを捨てると絵が崩れ、全部捨てるとそこで画面が止まったときに最後の絵が届かない。"""
    last = MAX_BACKLOG + 5
    source = Source([delta(0), key(1)] + [delta(i) for i in range(2, last + 1)])
    hub = Hub("s", lambda: source)
    async with hub.subscribe() as slow, hub.subscribe() as fast:
        await take(fast, last)
        assert [p.pts for p in await take(slow, last)] == list(range(1, last + 1))
    await hub.close()


async def test_restarts_and_marks_the_gap():
    sources = [Source([key(1)], end=True), Source([key(2)])]
    made = iter(sources)
    hub = Hub("s", lambda: next(made))
    async with hub.subscribe() as a:
        assert await take(a, 2) == [GAP, key(2)]  # 途切れる前の絵は、読まれていなくても渡さない
    await hub.close()
    assert all(s.stopped for s in sources)


async def test_gives_up_with_the_reason():
    made = []

    def source():
        made.append(Source(error=ConnectionError("no encoder")))
        return made[-1]

    hub = Hub("s", source)
    async with hub.subscribe() as a:
        with pytest.raises(StreamEnded, match="no encoder"):
            await take(a, 99)
    assert len(made) == hub_module.MAX_ATTEMPTS and all(s.stopped for s in made)
    made.clear()
    async with hub.subscribe() as b:  # あきらめた後でも、次の受け手が来たらまた試す
        with pytest.raises(StreamEnded):
            await take(b, 99)
    assert made


async def test_stops_when_nobody_watches_and_starts_again():
    sources = []

    def source():
        sources.append(Source([key(len(sources) + 1)]))
        return sources[-1]

    hub = Hub("s", source)
    async with hub.subscribe() as a:
        await take(a, 1)
    async with hub.subscribe() as a:  # すぐに戻ってきたら、動かしたまま使う
        assert [p.pts for p in await take(a, 1)] == [1]
    assert len(sources) == 1
    await asyncio.sleep(0.15)
    assert sources[0].stopped
    async with hub.subscribe() as a:
        assert [p.pts for p in await take(a, 1)] == [2]
    await hub.close()


def numbered():
    sources = []

    def source():
        sources.append(Source([key(len(sources) + 1)]))
        return sources[-1]

    return sources, source


async def test_stalled_stream_is_replaced_when_someone_joins(monkeypatch):
    """scrcpy が動いたまま映像だけ来なくなったら、次につないだ人をきっかけに入れ替える。先にいた人は切らない。"""
    monkeypatch.setattr(hub_module, "STALL_TIMEOUT", 0.05)
    sources, source = numbered()
    hub = Hub("s", source)
    async with hub.subscribe() as a:
        assert await take(a, 1) == [key(1)]
        await asyncio.sleep(0.1)
        async with hub.subscribe() as b:
            assert await take(b, 2) == [GAP, key(2)]  # 止まる前の絵は渡さない
            assert await take(a, 2) == [GAP, key(2)]
    await hub.close()
    assert len(sources) == 2 and all(s.stopped for s in sources)


async def test_short_pause_does_not_replace_the_stream():
    sources, source = numbered()
    hub = Hub("s", source)
    async with hub.subscribe() as a:
        await take(a, 1)
        await asyncio.sleep(0.1)
        async with hub.subscribe() as b:
            assert await take(b, 1) == [key(1)]
        assert not hub.restart_if_stalled()
    await hub.close()
    assert len(sources) == 1


async def test_restart_keeps_receivers_and_is_not_counted_as_a_failure():
    sources, source = numbered()
    hub = Hub("s", source)
    async with hub.subscribe() as a:
        await take(a, 1)
        for n in range(2, hub_module.MAX_ATTEMPTS + 3):
            assert await hub.restart(timeout=2)
            assert await take(a, 2) == [GAP, key(n)]
            assert sources[n - 2].stopped and not sources[n - 1].stopped  # 古い方を止めてから、1 本だけ動かす
    await hub.close()


async def test_restart_reports_that_no_video_came():
    made = iter([Source([key(1)]), Source()])
    hub = Hub("s", lambda: next(made))
    async with hub.subscribe() as a:
        await take(a, 1)
        assert not await hub.restart(timeout=0.1)
        assert await take(a, 1) == [GAP]  # 受け手は切らない。映像が戻れば続きを受け取れる
    await hub.close()


async def test_restart_needs_a_running_stream():
    hub = Hub("s", Source)
    assert not hub.running
    async with hub.subscribe():
        assert hub.running
    await hub.close()
    assert not hub.running


async def test_stopping_twice_still_waits_for_the_cleanup():
    """止めている途中にもう一度止められても（アイドルの停止に続く close など）、起動の後始末を待ってから終わる。"""

    class Slow(Source):
        cleaned = False

        async def start(self):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.1)
                self.cleaned = True
                raise

    source = Slow()
    hub = Hub("s", lambda: source)
    async with hub.subscribe():
        await asyncio.sleep(0.01)
        hub._task.cancel()
        await asyncio.sleep(0.01)
        await hub.close()
        assert source.cleaned


async def test_a_new_stream_is_not_taken_for_a_stalled_one(caplog):
    _, source = numbered()
    hub = Hub("s", source)
    async with hub.subscribe() as a, hub.subscribe():  # 2 人目は、scrcpy が動き出す前につなぐ
        await take(a, 1)
    await asyncio.sleep(0.15)  # 受け手がいなくなって止まる
    async with hub.subscribe() as a, hub.subscribe():
        await take(a, 1)
    await hub.close()
    assert "no video" not in caplog.text
