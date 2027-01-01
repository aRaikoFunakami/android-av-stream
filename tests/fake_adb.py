"""テスト用の adb。forward で決めたポートで scrcpy-server の代わりに待ち受ける。"""
import json
import os
import signal
import socket
import sys
import time
from pathlib import Path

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
        if "control=true" in args:
            connection.sendall(b"\x00")
            with open(root / "control", "ab", buffering=0) as f:
                if config.get("control_dies"):
                    time.sleep(0.3)
                    sys.exit()
                while data := connection.recv(4096):
                    f.write(data)
        else:
            run = min(run, len(config["closes"]) - 1)
            connection.sendall((root / f"run{run}").read_bytes())
            if not config["closes"][run]:
                time.sleep(60)
