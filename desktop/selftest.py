"""End-to-end self test: starts a host and connects a client to it on this machine.

Checks TLS + login, screen capture, frame streaming, mouse movement and that a
wrong password is refused.  Used by the GitHub build (on real Windows) and handy
locally:  python selftest.py
"""
import io
import os
import sys
import tempfile
import threading
import time

import host_server as H
from client_core import AuthError, Connection
from PIL import Image

PORT = 18765


def main():
    results = []

    def check(name, ok, detail=""):
        results.append(ok)
        print("[%s] %s %s" % ("PASS" if ok else "FAIL", name, detail), flush=True)

    tmp = tempfile.mkdtemp()
    cfg = {"port": PORT, "bind": "127.0.0.1", "cert_dir": tmp, "keep_awake": False}
    H.set_password(cfg, "selftest-password")
    srv = H.HostServer(cfg)
    srv.start()
    check("host started", True, "(input backend: %s, ID %s)" % (srv.input.name, cfg["host_id"]))
    check("TLS certificate created", os.path.exists(os.path.join(tmp, "host_cert.pem")))

    try:
        Connection("127.0.0.1:%d" % PORT).connect(password="wrong-password")
        check("wrong password refused", False)
    except AuthError:
        check("wrong password refused", True)

    c = Connection("127.0.0.1:%d" % PORT)
    info = c.connect(password="selftest-password")
    check("login over TLS", info.get("t") == "auth_ok", "monitors=%s" % info.get("monitors"))

    frames, curs, done = [], [], threading.Event()

    def on_frame(b):
        frames.append(Image.open(io.BytesIO(b)).size)
        c.ack()
    c.start(on_frame, lambda m: m.get("t") == "cur" and curs.append(m), lambda e: done.set())
    c.start_stream(monitor=0, quality=60, fps=15, maxw=1280, maxh=1280)
    time.sleep(2)
    check("screen frames received", len(frames) > 0, "first frame size=%s" % (frames[:1],))

    c.move(0.25, 0.25)
    time.sleep(0.5)
    mon = info["monitors"][0]
    pos = srv.input.cursor()
    want = (mon["left"] + round(0.25 * (mon["width"] - 1)), mon["top"] + round(0.25 * (mon["height"] - 1)))
    check("mouse moved", pos is not None and abs(pos[0] - want[0]) <= 2 and abs(pos[1] - want[1]) <= 2,
          "cursor=%s expected=%s" % (pos, want))
    check("cursor updates received", len(curs) > 0)
    c.key("ShiftLeft", True)
    c.key("ShiftLeft", False)
    c.close()
    done.wait(3)
    srv.stop()

    print("\n%d/%d checks passed" % (sum(results), len(results)))
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
