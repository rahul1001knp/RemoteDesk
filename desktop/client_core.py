"""Network side of the desktop client (no GUI code; easy to test).

Connects to a laptop either
  * by 9-digit ID through your relay server, or
  * directly by IP/name (same Wi-Fi, Tailscale, port forwarding).
Either way the session is TLS end-to-end, and both sides prove they know the
password, bound to the TLS certificate, so the relay can't intercept it.
"""
import collections
import hashlib
import hmac
import json
import secrets
import select
import socket
import ssl
import threading

import rdproto as P


class AuthError(Exception):
    pass


class NeedPassword(Exception):
    pass


class ConnectFailed(Exception):
    pass


def _open_raw(target, relay, timeout):
    """TCP socket to the host: direct, or through the relay (by ID)."""
    hid = P.normalize_id(target)
    if hid:
        if not relay:
            raise ConnectFailed("Set the relay server address to connect by ID.")
        rhost, rport = P.split_hostport(relay, P.RELAY_DEFAULT_PORT)
        try:
            sock = socket.create_connection((rhost, rport), timeout=timeout)
        except OSError as e:
            raise ConnectFailed("Can't reach relay %s:%s (%s)" % (rhost, rport, e))
        try:
            P.read_msg_sock(sock, 4096)                       # relay_hello
            sock.sendall(P.pack_json({"t": "connect", "id": hid}))
            _, payload = P.read_msg_sock(sock, 4096)
            res = json.loads(payload)
            if res.get("t") != "connected":
                raise ConnectFailed(res.get("msg", "Relay refused the connection"))
            return sock
        except Exception:
            sock.close()
            raise
    host, port = P.split_hostport(target, P.DEFAULT_PORT)
    try:
        return socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        raise ConnectFailed("Can't reach %s:%s (%s)" % (host, port, e))


class Connection:
    def __init__(self, target, relay=None):
        self.target = target.strip()
        self.relay = (relay or "").strip()
        self.sock = None
        self.salt = None
        self.key_hex = None
        self.info = {}
        self.closed = False
        self.bytes_in = 0
        self._out = collections.deque()
        self._out_lock = threading.Lock()
        self._wake_r = self._wake_w = None
        self._thread = None

    # ------------------------------------------------------------- connect
    def connect(self, password=None, saved_key=None, saved_salt=None, timeout=15):
        """Blocking connect + mutual login.  Returns the host's auth_ok message."""
        raw = _open_raw(self.target, self.relay, timeout)
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE      # identity is verified by the password proofs below
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            sock = ctx.wrap_socket(raw)
        except (ssl.SSLError, OSError) as e:
            raw.close()
            raise ConnectFailed("Secure connection failed (%s). Is the laptop running the "
                                "latest RemoteDesk Host?" % e)
        self.sock = sock
        try:
            fp = hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()
            _, payload = P.read_msg_sock(sock, 4096)
            hello = json.loads(payload)
            if hello.get("t") == "auth_fail":
                raise AuthError(hello.get("msg", "Refused"))
            if hello.get("t") != "hello":
                raise AuthError("Not a RemoteDesk host")
            self.salt = hello["salt"]
            if password:
                key = P.derive_key(password, self.salt, int(hello.get("iter", P.PBKDF2_ITER)))
            elif saved_key and saved_salt == self.salt:
                key = bytes.fromhex(saved_key)
            else:
                raise NeedPassword()
            cnonce = secrets.token_hex(16)
            sock.sendall(P.pack_json({"t": "auth", "cnonce": cnonce,
                                      "mac": P.client_proof(key, hello["nonce"], cnonce, fp)}))
            _, payload = P.read_msg_sock(sock, 1 << 20)
            res = json.loads(payload)
            if res.get("t") != "auth_ok":
                raise AuthError(res.get("msg", "Login failed"))
            if not hmac.compare_digest(str(res.get("proof", "")),
                                       P.host_proof(key, hello["nonce"], cnonce, fp)):
                raise AuthError("Laptop identity check failed - connection may be intercepted.")
            self.key_hex = key.hex()
            self.info = res
            return res
        except Exception:
            self.close()
            raise

    # ----------------------------------------------------------- I/O loop
    def start(self, on_frame, on_message, on_closed):
        """Start the network thread.  on_frame(jpeg_bytes) / on_message(dict)
        run on that thread; on_closed(error_or_None) once at the end.
        One thread does all TLS reads and writes (TLS sockets aren't safe to
        read and write from different threads at the same time)."""
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self.sock.setblocking(False)

        def run():
            err = None
            inbuf = bytearray()
            outbuf = b""
            try:
                while not self.closed:
                    with self._out_lock:
                        while self._out:
                            outbuf += self._out.popleft()
                    buffered = self.sock.pending() > 0   # decrypted data select can't see
                    rl, wl, _ = select.select([self.sock, self._wake_r],
                                              [self.sock] if outbuf else [], [],
                                              0 if buffered else 1.0)
                    if buffered and self.sock not in rl:
                        rl.append(self.sock)
                    if self._wake_r in rl:
                        try:
                            self._wake_r.recv(4096)
                        except BlockingIOError:
                            pass
                    if outbuf and (wl or rl):
                        try:
                            n = self.sock.send(outbuf[:16384])
                            outbuf = outbuf[n:]
                        except (ssl.SSLWantWriteError, ssl.SSLWantReadError, BlockingIOError):
                            pass
                    if self.sock in rl:
                        while True:                 # drain everything TLS has decrypted
                            try:
                                chunk = self.sock.recv(1 << 16)
                            except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                                break
                            if not chunk:
                                raise ConnectionError("Laptop closed the connection")
                            inbuf += chunk
                            self.bytes_in += len(chunk)
                            if not self.sock.pending():
                                break
                        while len(inbuf) >= P.HEADER.size:
                            mtype, length = P.HEADER.unpack_from(inbuf)
                            if length > P.MAX_SERVER_MSG:
                                raise ValueError("message too large")
                            if len(inbuf) < P.HEADER.size + length:
                                break
                            payload = bytes(inbuf[P.HEADER.size:P.HEADER.size + length])
                            del inbuf[:P.HEADER.size + length]
                            if mtype == P.MSG_JPEG:
                                on_frame(payload)
                            elif mtype == P.MSG_JSON:
                                on_message(json.loads(payload))
            except Exception as e:
                err = None if self.closed else e
            self.close()
            on_closed(err)
        self._thread = threading.Thread(target=run, name="rd-net", daemon=True)
        self._thread.start()

    def close(self):
        self.closed = True
        for s in (self.sock, self._wake_r, self._wake_w):
            if s:
                try:
                    s.close()
                except OSError:
                    pass

    # ---------------------------------------------------------------- send
    def send(self, obj):
        if self.closed:
            return
        with self._out_lock:
            self._out.append(P.pack_json(obj))
        try:
            self._wake_w.send(b"x")
        except (OSError, AttributeError):
            pass

    def start_stream(self, **settings):
        self.send(dict(settings, t="start"))

    def settings(self, **settings):
        self.send(dict(settings, t="settings"))

    def ack(self):
        self.send({"t": "ack"})

    def move(self, x, y):
        self.send({"t": "mm", "x": round(x, 5), "y": round(y, 5)})

    def button(self, b, down, x=None, y=None):
        m = {"t": "mb", "b": b, "d": bool(down)}
        if x is not None:
            m.update(x=round(x, 5), y=round(y, 5))
        self.send(m)

    def wheel(self, dx=0, dy=0):
        self.send({"t": "wh", "dx": int(dx), "dy": int(dy)})

    def key(self, code, down):
        self.send({"t": "k", "c": code, "d": bool(down)})

    def text(self, s):
        self.send({"t": "txt", "s": s})

    def combo(self, *codes):
        self.send({"t": "combo", "c": list(codes)})

    def ping(self, ts):
        self.send({"t": "ping", "ts": ts})
