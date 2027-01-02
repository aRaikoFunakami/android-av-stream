"""テスト用の adb。forward で決めたポートで scrcpy-server の代わりに待ち受ける。"""
import json
import os
import signal
import socket
import struct
import sys
import time
from pathlib import Path


def now_us():
    return time.monotonic_ns() // 1000 + config.get("uptime_us", 0)


def stamped(frame, at):
    """撮った時刻を、絵に影響しない NAL（SEI）に書いて付ける。受けた側で、時刻がずれていないかを照らす。"""
    return b"\x00\x00\x00\x01\x06\x05" + b"%016x" % at + b"\x80" + frame


SESSION = struct.pack(">III", 1 << 31, 320, 240)  # 圧縮を始めるたびに、キーフレームの前に来る


def send_packet(connection, flags, data):
    connection.sendall(struct.pack(">QI", flags, len(data)) + data)


root = Path(os.environ["FAKE_ADB_ROOT"])
config = json.loads((root / "config.json").read_text())
args = sys.argv[3:]  # adb -s SERIAL を除く
with open(root / "calls", "a") as f:
    f.write(" ".join(args) + "\n")

if config["state"] != "device":
    sys.exit(f"error: device '{sys.argv[2]}' not found")
if args[0] == "get-state":
    print("device")
elif args[0] == "get-serialno":
    print("emulator-5554")
elif args[:2] == ["forward", "tcp:0"]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (root / args[2].rsplit("_", 1)[1]).write_text(str(port))
    time.sleep(0.3)
    print(port)
elif args[0] == "shell" and "dumpsys" in args:
    print("Display: mDisplayId=0\n  cur=1000x2000 app=1000x1900")
elif args[0] == "shell" and "app_process" in args:
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    scid = next(a for a in args if a.startswith("scid=")).removeprefix("scid=")
    run = sum("app_process" in c for c in (root / "calls").read_text().splitlines()) - 1
    if config.get("exits"):
        sys.exit("ERROR: " + config["exits"])
    with socket.create_server(("127.0.0.1", int((root / scid).read_text()))) as server:
        server.accept()[0].close()  # 準備ができる前の adb forward は、受け付けてすぐ閉じる
        connection = server.accept()[0]
        if "audio=true" in args:
            if (root / "audio").exists():
                connection.sendall((root / "audio").read_bytes())
                if config.get("audio_rate"):  # 実際の速さで送り続ける。時刻は手元の時計
                    for _ in range(3000):
                        at = now_us()
                        if config.get("audio_bunched"):  # Android 標準の圧縮器は、処理がかたまると、ほぼ同じ時刻の音を続けて出す
                            at = at // 60_000 * 60_000 + at // 20_000 % 3 * 5
                        send_packet(connection, 1 << 61 | at, b"\xfc" + b"%016x" % at)
                        time.sleep(0.02)
            time.sleep(60)
        elif "control=true" in args and "video=false" in args:
            connection.sendall(b"\x00")
            with open(root / "control", "ab", buffering=0) as f:
                if config.get("control_dies"):
                    time.sleep(0.3)
                    sys.exit()
                while data := connection.recv(4096):
                    f.write(data)
        else:
            connection.sendall(b"\x00")  # 本物と同じく、映像の口がつながったらすぐ 1 バイト送る
            if "control=true" in args:
                requests = server.accept()[0]
            if config.get("live"):  # 動いた後に止まる画面。時刻は手元の時計で、更新を頼まれたらキーフレームを返す
                frames = [bytes.fromhex(f) for f in json.loads((root / "frames").read_text())]
                connection.sendall(b"h264" + SESSION)
                start = time.monotonic()
                for i in range(config["live"]):
                    at, n = now_us(), i % len(frames)
                    send_packet(connection, (1 << 61 if n == 0 else 0) | at, stamped(frames[n], at))
                    time.sleep(1 / 30)
                while requests.recv(1):
                    with open(root / "refreshes", "a") as f:
                        f.write(f"{time.monotonic() - start:.2f}\n")
                    connection.sendall(SESSION)
                    at = now_us()
                    send_packet(connection, 1 << 61 | at, stamped(frames[0], at))
                sys.exit()
            run = min(len([c for c in (root / "calls").read_text().splitlines() if "app_process" in c and "audio=true" not in c]),
                      len(config["closes"])) - 1
            connection.sendall((root / f"run{run}").read_bytes()[1:])
            if not config["closes"][run]:
                time.sleep(60)
