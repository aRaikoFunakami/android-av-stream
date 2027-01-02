"""scrcpy の見出しの読み取りと、起動・後始末。"""

import asyncio

import pytest
from conftest import packets, scrcpy_bytes

from android_av_stream.scrcpy import DeviceNotFound, Scrcpy, require_device, split_nals

KEY, CONFIG = 1 << 61, 1 << 62
SPS, PPS = b"\x00\x00\x00\x01\x67\x42", b"\x00\x00\x00\x01\x68\xce"
IDR, P = b"\x00\x00\x00\x01\x65\x88", b"\x00\x00\x00\x01\x41\x9a"


def test_split_nals_normalizes_start_codes():
    assert split_nals(SPS + PPS[1:] + IDR) == [SPS, PPS, IDR]
    assert split_nals(b"") == []


async def _read(device, items):
    device.set(runs=[(scrcpy_bytes(items), True)])
    source = Scrcpy("emulator-5554", "video", [])
    await source.start()
    try:
        return [p async for p in source.packets()]
    finally:
        await source.stop()


async def test_packets_keep_device_time_and_carry_headers(device):
    """SPS / PPS は次のキーフレームに付ける。自分で付ける端末では二重にしない。"""
    got = await _read(device, [(CONFIG, SPS + PPS), (KEY | 1000, IDR), (2000, P), (KEY | 3000, SPS + PPS + IDR)])
    assert [(p.pts, p.key, p.data) for p in got] == [
        (1000, True, SPS + PPS + IDR), (2000, False, P), (3000, True, SPS + PPS + IDR)]


async def test_a_restarted_encoder_does_not_shift_the_reading(device):
    """回転や映像の更新のたびに、data の続かない 12 バイトの印が来る。"""
    first, second = (scrcpy_bytes([(KEY | at, SPS + PPS + IDR)]) for at in (1000, 2000))
    device.set(runs=[(first + second[5:], True)])  # 2 つ目は、先頭の 1 バイトとコーデックを除いた、印から
    source = Scrcpy("emulator-5554", "video", [])
    await source.start()
    try:
        assert [(p.pts, p.key) async for p in source.packets()] == [(1000, True), (2000, True)]
    finally:
        await source.stop()


async def test_stop_removes_only_its_own_things(device):
    device.set(runs=[(scrcpy_bytes([]), False)])
    source = Scrcpy("emulator-5554", "video", [])
    await source.start()
    await source.stop()
    removed = device.calls("--remove")
    assert len(removed) == 1 and "--remove-all" not in removed[0]
    assert device.calls(f"pkill -f [s]cid={source.scid}")


async def test_start_reports_why_the_server_exited_and_cleans_up(device):
    device.set(exits="Could not create encoder")
    source = Scrcpy("emulator-5554", "video", [])
    with pytest.raises(ConnectionError, match="Could not create encoder"):
        await source.start()
    assert device.calls("--remove")


@pytest.mark.parametrize("during", ["forward tcp:0", "app_process"])
async def test_cancelled_start_cleans_up(device, during):
    device.set(runs=[(scrcpy_bytes([]), False)])
    source = Scrcpy("emulator-5554", "video", [])
    task = asyncio.create_task(source.start())
    while not device.calls(during):
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert device.calls("--remove")


async def test_cancelling_again_during_cleanup_leaves_nothing_behind(device):
    device.set(runs=[(scrcpy_bytes([]), False)])
    source = Scrcpy("emulator-5554", "video", [])
    await source.start()
    task = asyncio.create_task(source.stop())
    for _ in range(3):
        await asyncio.sleep(0.05)
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert device.calls("pkill") and device.calls("--remove")


async def test_missing_device_is_distinguished(device):
    await require_device("emulator-5554")
    device.set(state="gone")
    with pytest.raises(DeviceNotFound):
        await require_device("emulator-5554")


def test_fixture_is_decodable_packets():
    assert len(packets("red")) == 12
