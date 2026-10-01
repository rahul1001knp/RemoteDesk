"""RemoteDesk host server: accepts clients, streams the screen, injects input.

Runs its own asyncio loop on a background thread so the GUI (host_app.py)
stays responsive.  Can also run headless:  python host_server.py
"""
import asyncio
import concurrent.futures
import json
import logging
import secrets
import socket
import ssl
import threading
import time

import rdproto as P
from host_capture import Capturer
from host_inputs import make_backend

log = logging.getLogger("remotedesk.host")

MAX_INFLIGHT = 2          # frames sent but not yet acknowledged by the client
LOCK_AFTER_FAILS = 5
LOCK_SECONDS = 60


def _clamp(v, lo, hi, default):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


class Session:
    def __init__(self, server, reader, writer, peer, monitors):
        self.server = server
        self.reader = reader
        self.writer = writer
        self.peer = peer
        self.monitors = monitors
        self.send_lock = asyncio.Lock()
        self.credits = MAX_INFLIGHT
        self.credit_event = asyncio.Event()
        self.settings_event = asyncio.Event()
        self.monitor = 0
        self.quality = 60
        self.fps = 15.0
        self.maxw = self.maxh = None
        self.scale = 1.0
        self.force = True
        self.streaming = False
        self.closed = False
        self.keys_down = set()
        self.buttons_down = set()
        self.frames = 0
        self.bytes = 0

    # --------------------------------------------------------------- sending
    async def send(self, data):
        async with self.send_lock:
            self.writer.write(data)
            await self.writer.drain()

    async def send_json(self, obj):
        await self.send(P.pack_json(obj))

    # ------------------------------------------------------------- settings
    def apply_settings(self, m):
        if "monitor" in m:
            self.monitor = int(_clamp(m["monitor"], 0, len(self.monitors) - 1, 0))
        if "quality" in m:
            self.quality = int(_clamp(m["quality"], 10, 95, 60))
        if "fps" in m:
            self.fps = _clamp(m["fps"], 1, 30, 15)
        if "scale" in m:
            self.scale = _clamp(m["scale"], 0.1, 1.0, 1.0)
        if "maxw" in m:
            self.maxw = int(_clamp(m["maxw"], 64, 10000, 1920)) if m["maxw"] else None
        if "maxh" in m:
            self.maxh = int(_clamp(m["maxh"], 64, 10000, 1080)) if m["maxh"] else None
        self.force = True
        self.settings_event.set()

    def effective_scale(self):
        mon = self.monitors[self.monitor]
        s = self.scale
        if self.maxw:
            s = min(s, self.maxw / mon["width"])
        if self.maxh:
            s = min(s, self.maxh / mon["height"])
        return max(0.1, min(1.0, s))

    # ---------------------------------------------------------------- input
    def to_pixels(self, x, y):
        mon = self.monitors[self.monitor]
        x = _clamp(x, 0.0, 1.0, 0.5)
        y = _clamp(y, 0.0, 1.0, 0.5)
        return (mon["left"] + round(x * (mon["width"] - 1)),
                mon["top"] + round(y * (mon["height"] - 1)))

    def handle_input(self, m):
        inp = self.server.input
        t = m.get("t")
        if t == "mm":
            inp.move(*self.to_pixels(m.get("x"), m.get("y")))
        elif t == "mb":
            if "x" in m and "y" in m:
                inp.move(*self.to_pixels(m["x"], m["y"]))
            b = int(_clamp(m.get("b"), 0, 2, 0))
            down = bool(m.get("d"))
            inp.button(b, down)
            (self.buttons_down.add if down else self.buttons_down.discard)(b)
        elif t == "wh":
            inp.wheel(int(_clamp(m.get("dx", 0), -2400, 2400, 0)),
                      int(_clamp(m.get("dy", 0), -2400, 2400, 0)))
        elif t == "k":
            code = str(m.get("c", ""))[:32]
            down = bool(m.get("d"))
            if inp.key(code, down):
                (self.keys_down.add if down else self.keys_down.discard)(code)
        elif t == "txt":
            inp.text(str(m.get("s", ""))[:2000])
        elif t == "combo":
            codes = [str(c)[:32] for c in m.get("c", [])][:6]
            for c in codes:
                inp.key(c, True)
            for c in reversed(codes):
                inp.key(c, False)

    def release_all(self):
        inp = self.server.input
        for c in list(self.keys_down):
            try:
                inp.key(c, False)
            except Exception:
                pass
        for b in list(self.buttons_down):
            try:
                inp.button(b, False)
            except Exception:
                pass
        self.keys_down.clear()
        self.buttons_down.clear()

    # ------------------------------------------------------------ main loops
    async def reader_loop(self):
        while True:
            mtype, payload = await P.read_msg(self.reader, P.MAX_CLIENT_MSG)
            if mtype != P.MSG_JSON:
                continue
            m = json.loads(payload)
            t = m.get("t")
            if t == "ack":
                self.credits = min(MAX_INFLIGHT, self.credits + 1)
                self.credit_event.set()
            elif t in ("start", "settings"):
                self.apply_settings(m)
                if t == "start":
                    self.streaming = True
            elif t == "ping":
                await self.send_json({"t": "pong", "ts": m.get("ts")})
            elif t == "refresh":
                self.force = True
            else:
                try:
                    self.handle_input(m)
                except Exception as e:  # never let a bad event kill the session
                    log.warning("input error from %s: %s", self.peer, e)

    async def stream_loop(self):
        loop = asyncio.get_running_loop()
        srv = self.server
        last_crc = None
        last_cur = None
        error_shown = False
        while not self.closed:
            if not self.streaming:
                self.settings_event.clear()
                await self.settings_event.wait()
                continue
            t0 = time.monotonic()
            interval = 1.0 / self.fps

            # Cursor position is sent independently of frames (cheap, smooth).
            cur = self.cursor_msg()
            if cur != last_cur:
                last_cur = cur
                await self.send_json(cur)

            if self.credits <= 0:
                self.credit_event.clear()
                try:
                    await asyncio.wait_for(self.credit_event.wait(), 0.05)
                except asyncio.TimeoutError:
                    pass
                continue

            force, self.force = self.force, False
            try:
                kind, jpeg, crc = await loop.run_in_executor(
                    srv.cap_exec, srv.capturer.grab, self.monitor,
                    self.effective_scale(), self.quality, None if force else last_crc)
                if error_shown:
                    error_shown = False
                    await self.send_json({"t": "status", "msg": ""})
            except Exception as e:
                log.warning("capture failed: %s", e)
                await loop.run_in_executor(srv.cap_exec, srv.capturer.reset)
                if not error_shown:
                    error_shown = True
                    await self.send_json({"t": "status", "msg":
                                          "Screen unavailable (PC locked or display changing)"})
                self.force = True
                await asyncio.sleep(1.0)
                continue

            if kind == "frame":
                last_crc = crc
                self.credits -= 1
                await self.send(P.pack(P.MSG_JPEG, jpeg))
                self.frames += 1
                self.bytes += len(jpeg)

            wait = interval - (time.monotonic() - t0)
            if wait > 0:
                await asyncio.sleep(wait)

    def cursor_msg(self):
        try:
            pos = self.server.input.cursor()
        except Exception:
            pos = None
        mon = self.monitors[self.monitor]
        if not pos:
            return {"t": "cur", "v": False}
        x = (pos[0] - mon["left"]) / max(1, mon["width"] - 1)
        y = (pos[1] - mon["top"]) / max(1, mon["height"] - 1)
        vis = 0 <= x <= 1 and 0 <= y <= 1
        return {"t": "cur", "v": vis, "x": round(x, 4), "y": round(y, 4)}

    async def run(self):
        stream = asyncio.ensure_future(self.stream_loop())
        try:
            await self.reader_loop()
        finally:
            self.closed = True
            self.settings_event.set()
            stream.cancel()
            try:
                await stream
            except (asyncio.CancelledError, Exception):
                pass
            self.release_all()


class HostServer:
    """Owns the listener, the relay link, the capture thread and input backend.

    config keys: port, salt, key (hex PBKDF2 of the password), iter, keep_awake,
                 allow_direct, host_id, host_secret, relay ("ip:port"), relay_key
    """

    def __init__(self, config, on_change=None, save_config=None):
        self.config = config
        self.on_change = on_change or (lambda: None)
        self.save_config = save_config or (lambda: None)
        self.sessions = []
        self.fail_count = 0
        self.locked_until = 0.0
        self.loop = None
        self.thread = None
        self.server = None
        self.error = None
        self.ready = threading.Event()
        self.capturer = Capturer()
        self.cap_exec = concurrent.futures.ThreadPoolExecutor(1, "capture")
        self.input = None
        self.relay_task = None
        self.relay_status = "Not set up"
        ensure_identity(config)
        cert, key, self.fingerprint = P.ensure_host_cert(P.app_data_dir() if not
                                                         config.get("cert_dir") else config["cert_dir"])
        self.ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.ssl_ctx.load_cert_chain(cert, key)

    # ------------------------------------------------------------ lifecycle
    def start(self):
        self.thread = threading.Thread(target=self._run, name="host-server", daemon=True)
        self.thread.start()
        self.ready.wait(15)
        if self.error:
            raise self.error

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.input = make_backend()
            if self.config.get("keep_awake", True):
                self.input.keep_awake()
            if self.config.get("allow_direct", True):
                self.server = self.loop.run_until_complete(asyncio.start_server(
                    lambda r, w: self._handle(r, w, None), host=self.config.get("bind", "0.0.0.0"),
                    port=int(self.config.get("port", P.DEFAULT_PORT)), ssl=self.ssl_ctx,
                    ssl_handshake_timeout=15))
                log.info("direct connections on port %s", self.config.get("port"))
        except Exception as e:
            self.error = e
            self.ready.set()
            return
        self._start_relay()
        log.info("host ready (input: %s, ID %s)", self.input.name, self.config["host_id"])
        self.ready.set()
        self.loop.run_forever()

    def stop(self):
        if self.loop and self.loop.is_running():
            async def _shutdown():
                if self.server:
                    self.server.close()
                if self.relay_task:
                    self.relay_task.cancel()
                for s in list(self.sessions):
                    s.writer.close()
                await asyncio.sleep(0.2)
                self.loop.stop()
            asyncio.run_coroutine_threadsafe(_shutdown(), self.loop)
            self.thread.join(3)

    def disconnect_all(self):
        if self.loop:
            for s in list(self.sessions):
                self.loop.call_soon_threadsafe(s.writer.close)

    def clients(self):
        return [s.peer for s in self.sessions]

    def restart_relay(self):
        """Call after changing config['relay'] / ['relay_key'] (thread-safe)."""
        if self.loop:
            self.loop.call_soon_threadsafe(self._start_relay)

    # ---------------------------------------------------------------- relay
    def _set_relay_status(self, s):
        if s != self.relay_status:
            self.relay_status = s
            log.info("relay: %s", s)
            self.on_change()

    def _start_relay(self):
        if self.relay_task:
            self.relay_task.cancel()
            self.relay_task = None
        if self.config.get("relay"):
            self.relay_task = asyncio.ensure_future(self._relay_loop())
        else:
            self._set_relay_status("Not set up")

    async def _relay_loop(self):
        backoff = 2
        send_secret = False
        while True:
            try:
                rhost, rport = P.split_hostport(self.config["relay"], P.RELAY_DEFAULT_PORT)
            except ValueError:
                self._set_relay_status("Invalid relay address")
                return
            writer = None
            try:
                self._set_relay_status("Connecting to relay...")
                reader, writer = await asyncio.wait_for(asyncio.open_connection(rhost, rport), 15)
                hello = await self._relay_read(reader, 15)
                hid, secret = self.config["host_id"], self.config["host_secret"]
                msg = {"t": "register", "id": hid,
                       "sproof": P.relay_mac(secret, "id", hello["nonce"], hid)}
                if self.config.get("relay_key"):
                    msg["kproof"] = P.relay_mac(self.config["relay_key"], "rk", hello["nonce"], hid)
                if send_secret:
                    msg["secret"] = secret
                writer.write(P.pack_json(msg))
                await writer.drain()
                res = await self._relay_read(reader, 15)
                if res.get("t") == "error":
                    writer.close()
                    code = res.get("code")
                    if code == "need_secret" and not send_secret:
                        send_secret = True          # first registration of this ID
                        continue
                    if code == "id_taken":          # someone else owns it: pick a new ID
                        new_identity(self.config)
                        self.save_config()
                        send_secret = True
                        self.on_change()
                        continue
                    self._set_relay_status("Relay refused: %s" % res.get("msg", code))
                    await asyncio.sleep(60)
                    continue
                send_secret = False
                backoff = 2
                self._set_relay_status("Online - reachable by ID")
                pinger = asyncio.ensure_future(self._relay_pinger(writer))
                try:
                    while True:
                        m = await self._relay_read(reader, 70)
                        if m.get("t") == "incoming":
                            asyncio.ensure_future(self._accept_relayed(rhost, rport, str(m.get("sid"))))
                finally:
                    pinger.cancel()
            except asyncio.CancelledError:
                if writer:
                    writer.close()
                raise
            except Exception as e:
                if isinstance(e, (asyncio.IncompleteReadError, ConnectionError)):
                    why = "connection lost"
                elif isinstance(e, asyncio.TimeoutError):
                    why = "no response"
                else:
                    why = str(e)[:60] or e.__class__.__name__
                self._set_relay_status("Offline - can't reach relay (%s), retrying" % why)
            if writer:
                writer.close()
            await asyncio.sleep(backoff)
            backoff = min(60, backoff * 2)

    @staticmethod
    async def _relay_read(reader, timeout):
        mtype, payload = await asyncio.wait_for(P.read_msg(reader, 4096), timeout)
        return json.loads(payload)

    @staticmethod
    async def _relay_pinger(writer):
        while True:
            await asyncio.sleep(25)
            writer.write(P.pack_json({"t": "ping"}))
            await writer.drain()

    async def _accept_relayed(self, rhost, rport, sid):
        """Open a data connection for one incoming client, then run TLS over it."""
        loop = asyncio.get_running_loop()

        def open_data():
            sock = socket.create_connection((rhost, rport), timeout=15)
            try:
                _, payload = P.read_msg_sock(sock, 4096)
                nonce = json.loads(payload)["nonce"]
                hid = self.config["host_id"]
                sock.sendall(P.pack_json({"t": "data", "id": hid, "sid": sid, "proof":
                                          P.relay_mac(self.config["host_secret"], "sid", nonce, sid)}))
                _, payload = P.read_msg_sock(sock, 4096)   # reads exactly one message
                if json.loads(payload).get("t") != "paired":
                    raise ConnectionError("relay refused data connection")
                sock.settimeout(None)
                return sock
            except Exception:
                sock.close()
                raise
        try:
            sock = await loop.run_in_executor(None, open_data)
            proto = asyncio.StreamReaderProtocol(
                asyncio.StreamReader(limit=1 << 16),
                lambda r, w: self._handle(r, w, "via relay"))
            await loop.connect_accepted_socket(lambda: proto, sock, ssl=self.ssl_ctx,
                                               ssl_handshake_timeout=15)
        except Exception as e:
            log.warning("relayed connection %s failed: %s", sid, e)

    # --------------------------------------------------------------- client
    async def _handle(self, reader, writer, via):
        peername = writer.get_extra_info("peername") or ("?", "?")
        peer = via or "%s:%s" % peername[:2]
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        session = None
        try:
            if time.monotonic() < self.locked_until:
                writer.write(P.pack_json({"t": "auth_fail", "msg":
                                          "Too many wrong passwords. Try again in a minute."}))
                await writer.drain()
                return
            nonce = secrets.token_hex(16)
            writer.write(P.pack_json({
                "t": "hello", "v": P.PROTOCOL_VERSION, "name": socket.gethostname(),
                "salt": self.config["salt"], "iter": self.config.get("iter", P.PBKDF2_ITER),
                "nonce": nonce}))
            await writer.drain()
            mtype, payload = await asyncio.wait_for(P.read_msg(reader, 4096), 60)
            msg = json.loads(payload) if mtype == P.MSG_JSON else {}
            key = bytes.fromhex(self.config["key"])
            cnonce = str(msg.get("cnonce", ""))
            ok = False
            if msg.get("t") == "auth" and len(cnonce) == 32:
                try:
                    expected = P.client_proof(key, nonce, cnonce, self.fingerprint)
                    ok = secrets.compare_digest(str(msg.get("mac", "")), expected)
                except ValueError:
                    ok = False
            if not ok:
                self.fail_count += 1
                log.warning("failed login from %s (%d)", peer, self.fail_count)
                if self.fail_count >= LOCK_AFTER_FAILS:
                    self.locked_until = time.monotonic() + LOCK_SECONDS
                    self.fail_count = 0
                await asyncio.sleep(1.0)
                writer.write(P.pack_json({"t": "auth_fail", "msg": "Wrong password"}))
                await writer.drain()
                return
            self.fail_count = 0

            loop = asyncio.get_running_loop()
            monitors = await loop.run_in_executor(self.cap_exec, self.capturer.monitors)
            writer.write(P.pack_json({"t": "auth_ok", "monitors": monitors,
                                      "name": socket.gethostname(),
                                      "proof": P.host_proof(key, nonce, cnonce, self.fingerprint)}))
            await writer.drain()

            session = Session(self, reader, writer, peer, monitors)
            self.sessions.append(session)
            log.info("client connected: %s", peer)
            self.on_change()
            await session.run()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.TimeoutError, ssl.SSLError):
            pass
        except Exception as e:
            log.warning("session %s ended: %s", peer, e)
        finally:
            if session in self.sessions:
                self.sessions.remove(session)
                log.info("client disconnected: %s", peer)
                self.on_change()
            try:
                writer.close()
            except Exception:
                pass


# ------------------------------------------------------------------ helpers
def new_identity(cfg):
    cfg["host_id"] = P.new_host_id()
    cfg["host_secret"] = secrets.token_hex(32)


def ensure_identity(cfg):
    if not cfg.get("host_id") or not cfg.get("host_secret"):
        new_identity(cfg)


def load_host_config():
    import os
    path = os.path.join(P.app_data_dir(), "host.json")
    cfg = P.load_json(path, {})
    cfg.setdefault("port", P.DEFAULT_PORT)
    cfg.setdefault("keep_awake", True)
    cfg.setdefault("allow_direct", True)
    cfg.setdefault("iter", P.PBKDF2_ITER)
    cfg.setdefault("relay", "")
    cfg.setdefault("relay_key", "")
    if not cfg.get("host_id"):
        ensure_identity(cfg)
        P.save_json(path, cfg)
    return path, cfg


def set_password(cfg, password):
    salt = P.new_salt()
    cfg["salt"] = salt
    cfg["iter"] = P.PBKDF2_ITER
    cfg["key"] = P.derive_key(password, salt, P.PBKDF2_ITER).hex()


def main():
    """Headless mode:
        python host_server.py [--set-password] [--relay IP:PORT --relay-key KEY]"""
    import argparse
    import getpass
    ap = argparse.ArgumentParser()
    ap.add_argument("--set-password", action="store_true")
    ap.add_argument("--relay")
    ap.add_argument("--relay-key")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    path, cfg = load_host_config()
    if args.relay is not None:
        cfg["relay"] = args.relay
    if args.relay_key is not None:
        cfg["relay_key"] = args.relay_key
    if args.set_password or "key" not in cfg:
        while True:
            p1 = getpass.getpass("New RemoteDesk password (min 8 chars): ")
            if len(p1) >= 8 and p1 == getpass.getpass("Repeat password: "):
                break
            print("Passwords didn't match or too short, try again.")
        set_password(cfg, p1)
    P.save_json(path, cfg)
    srv = HostServer(cfg, save_config=lambda: P.save_json(path, cfg))
    srv.start()
    print("RemoteDesk host running. Laptop ID: %s   Ctrl+C to stop." % P.format_id(cfg["host_id"]))
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.stop()


if __name__ == "__main__":
    main()
