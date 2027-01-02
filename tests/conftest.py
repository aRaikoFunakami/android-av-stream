"""端末の代わり。fake_adb を PATH の adb にして、サービスが実際に行う起動・接続・後始末をそのまま通す。"""

import io
import json
import os
import stat
import struct
import sys
from pathlib import Path

import av
import pytest

HERE = Path(__file__).parent


def packets(name: str) -> list[bytes]:
    with av.open(io.BytesIO((HERE / f"{name}.h264").read_bytes()), format="h264") as container:
        return [bytes(p) for p in container.demux(video=0) if p.size]


SESSION = struct.pack(">III", 1 << 31, 320, 240)  # 圧縮を始めるたびに、キーフレームの前に来る


def scrcpy_bytes(items: list[tuple[int, bytes]]) -> bytes:
    """(flags と pts, 中身) を scrcpy の形にする。先頭は、準備完了の 1 バイトと映像の見出し（コーデック 4 バイトと、圧縮を始めた印 12 バイト）。"""
    return b"\x00" + b"h264" + SESSION + b"".join(struct.pack(">QI", f, len(d)) + d for f, d in items)


class Device:
    def __init__(self, root: Path) -> None:
        self.root = root

    def set(self, **config) -> None:
        """runs は、scrcpy-server を起動するたびに順に使う (送るバイト列, 送った後に閉じるか)。"""
        runs = config.pop("runs", [])
        for i, (data, _) in enumerate(runs):
            (self.root / f"run{i}").write_bytes(data)
        (self.root / "config.json").write_text(json.dumps({"state": "device", "closes": [c for _, c in runs], **config}))

    def calls(self, word: str = "") -> list[str]:
        log = self.root / "calls"
        return [c for c in log.read_text().splitlines() if word in c] if log.exists() else []


@pytest.fixture
def device(tmp_path, monkeypatch) -> Device:
    script = tmp_path / "adb"
    script.write_text(f"#!{sys.executable}\n" + (HERE / "fake_adb.py").read_text())
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_ADB_ROOT", str(tmp_path))
    fake = Device(tmp_path)
    fake.set()
    return fake
