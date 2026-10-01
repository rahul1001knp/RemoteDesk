#!/usr/bin/env python3
"""RemoteDesk relay server - lets devices reach your laptop by its ID.

Runs on any small Linux VM with a public IP (e.g. Oracle Cloud Always Free).
Pure Python standard library; no packages to install.

How it works
  * The laptop (host) keeps one outgoing "control" connection open and
    registers its 9-digit ID.
  * A phone/PC (client) connects and asks for that ID.
  * The relay tells the host, the host opens a "data" connection, and the
    relay pipes bytes between the two.  Everything inside is end-to-end TLS
    between client and host, so the relay never sees the screen or keystrokes.

Usage:  python3 relay_server.py [--config /path/relay.json]
relay.json: {"port": 443, "relay_key": "<hosts must know this>", "data_dir": "."}
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import struct
import time

HEADER = struct.Struct(">BI")
MSG_JSON = 1
HANDSHAKE_TIMEOUT = 15
PAIR_TIMEOUT = 15
CONTROL_IDLE_TIMEOUT = 100       # hosts ping every 25 s
CONNECTS_PER_MINUTE = 30         # per client IP (slows down ID guessing)
MAX_PENDING_PER_HOST = 5

log = logging.getLogger("relay")


def pack_json(obj):
    data = json.dumps(obj, separators=(",", ":")).encode()
    return HEADER.pack(MSG_JSON, len(data)) + data


async def read_json(reader, timeout):
    hdr = await asyncio.wait_for(reader.readexactly(HEADER.size), timeout)
    mtype, length = HEADER.unpack(hdr)
    if mtype != MSG_JSON or length > 4096:
        raise ValueError("bad handshake message")
    return json.loads(await asyncio.wait_for(reader.readexactly(length), timeout))


def mac(key, *parts):
    return hmac.new(key.encode(), b"|".join(p.encode() for p in parts), hashlib.sha256).hexdigest()


def valid_id(s):
    return isinstance(s, str) and len(s) == 9 and s.isdigit()


class Host:
    def __init__(self, hid, writer):
        self.id = hid
        self.writer = writer
        self.pending = {}          # sid -> Future resolved with (reader, writer)
        self.last_seen = time.monotonic()


class Relay:
    def __init__(self, cfg):
        self.cfg = cfg
        self.relay_key = cfg.get("relay_key", "")
        self.ids_path = os.path.join(cfg.get("data_dir", "."), "ids.json")
        try:
            with open(self.ids_path) as f:
                self.secrets = json.load(f)
        except (OSError, ValueError):
            self.secrets = {}
        self.hosts = {}            # id -> Host (online)
        self.rate = {}             # ip -> [timestamps]
        self.active_pipes = 0

    def save_ids(self):
        tmp = self.ids_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.secrets, f)
        os.replace(tmp, self.ids_path)

    def rate_ok(self, ip):
        now = time.monotonic()
        lst = [t for t in self.rate.get(ip, []) if now - t < 60]
        lst.append(now)
        self.rate[ip] = lst
        if len(self.rate) > 10000:
            self.rate = {k: v for k, v in self.rate.items() if v and now - v[-1] < 60}
        return len(lst) <= CONNECTS_PER_MINUTE

    # ----------------------------------------------------------- dispatch
    async def handle(self, reader, writer):
        peer = writer.get_extra_info("peername") or ("?", 0)
        ip = peer[0]
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        keep_open = False
        try:
            nonce = secrets.token_hex(16)
            writer.write(pack_json({"t": "relay_hello", "v": 1, "nonce": nonce}))
            await writer.drain()
            msg = await read_json(reader, HANDSHAKE_TIMEOUT)
            t = msg.get("t")
            if t == "register":
                await self.on_register(msg, nonce, reader, writer, ip)
            elif t == "connect":
                keep_open = await self.on_connect(msg, reader, writer, ip)
            elif t == "data":
                keep_open = await self.on_data(msg, nonce, reader, writer)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError,
                ValueError, json.JSONDecodeError):
            pass
        except Exception as e:
            log.warning("error from %s: %r", ip, e)
        finally:
            if not keep_open:
                writer.close()

    async def error(self, writer, code, msg):
        writer.write(pack_json({"t": "error", "code": code, "msg": msg}))
        await writer.drain()

    # ------------------------------------------------------------- hosts
    async def on_register(self, msg, nonce, reader, writer, ip):
        hid = msg.get("id")
        if not valid_id(hid):
            return await self.error(writer, "bad_id", "Invalid ID")
        if self.relay_key and not hmac.compare_digest(
                str(msg.get("kproof", "")), mac(self.relay_key, "rk", nonce, hid)):
            log.warning("host %s from %s: wrong relay key", hid, ip)
            return await self.error(writer, "relay_key", "Wrong relay key")
        secret = self.secrets.get(hid)
        if secret is None:
            # First time this ID is seen: the host claims it with its secret.
            secret = str(msg.get("secret", ""))
            if len(secret) < 32:
                return await self.error(writer, "need_secret", "Unknown ID")
            self.secrets[hid] = secret
            self.save_ids()
            log.info("new host ID %s registered from %s", hid, ip)
        elif not hmac.compare_digest(str(msg.get("sproof", "")), mac(secret, "id", nonce, hid)):
            log.warning("host %s from %s: wrong secret (ID taken)", hid, ip)
            return await self.error(writer, "id_taken", "This ID belongs to another computer")

        old = self.hosts.get(hid)
        if old:
            old.writer.close()
        host = Host(hid, writer)
        self.hosts[hid] = host
        writer.write(pack_json({"t": "registered", "id": hid}))
        await writer.drain()
        log.info("host %s online (%s), %d online", hid, ip, len(self.hosts))
        try:
            while True:
                m = await read_json(reader, CONTROL_IDLE_TIMEOUT)
                host.last_seen = time.monotonic()
                if m.get("t") == "ping":
                    writer.write(pack_json({"t": "pong"}))
                    await writer.drain()
        finally:
            if self.hosts.get(hid) is host:
                del self.hosts[hid]
                log.info("host %s offline, %d online", hid, len(self.hosts))
            for fut in host.pending.values():
                if not fut.done():
                    fut.cancel()

    async def on_data(self, msg, nonce, reader, writer):
        hid, sid = msg.get("id"), str(msg.get("sid", ""))
        host = self.hosts.get(hid)
        secret = self.secrets.get(hid)
        if not host or not secret or sid not in host.pending:
            await self.error(writer, "no_session", "Unknown session")
            return False
        if not hmac.compare_digest(str(msg.get("proof", "")), mac(secret, "sid", nonce, sid)):
            await self.error(writer, "bad_proof", "Bad proof")
            return False
        fut = host.pending.pop(sid)
        if fut.done():
            return False
        fut.set_result((reader, writer))
        return True                      # the client side now owns this connection

    # ----------------------------------------------------------- clients
    async def on_connect(self, msg, reader, writer, ip):
        hid = str(msg.get("id", "")).replace(" ", "")
        if not self.rate_ok(ip):
            await self.error(writer, "rate", "Too many attempts, wait a minute")
            return False
        host = self.hosts.get(hid) if valid_id(hid) else None
        if not host:
            await self.error(writer, "offline", "Laptop %s is offline or the ID is wrong" % hid)
            return False
        if len(host.pending) >= MAX_PENDING_PER_HOST:
            await self.error(writer, "busy", "Laptop is busy, try again")
            return False
        sid = secrets.token_hex(8)
        fut = asyncio.get_running_loop().create_future()
        host.pending[sid] = fut
        try:
            host.writer.write(pack_json({"t": "incoming", "sid": sid}))
            await host.writer.drain()
            h_reader, h_writer = await asyncio.wait_for(fut, PAIR_TIMEOUT)
        except (asyncio.TimeoutError, asyncio.CancelledError, ConnectionError):
            host.pending.pop(sid, None)
            await self.error(writer, "no_answer", "Laptop did not answer")
            return False
        h_writer.write(pack_json({"t": "paired"}))
        writer.write(pack_json({"t": "connected"}))
        await asyncio.gather(h_writer.drain(), writer.drain())
        log.info("session %s: %s -> host %s", sid, ip, hid)
        asyncio.ensure_future(self.pipe_pair(sid, reader, writer, h_reader, h_writer))
        return True

    async def pipe_pair(self, sid, r1, w1, r2, w2):
        self.active_pipes += 1
        moved = [0, 0]

        async def pump(src, dst, i):
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    moved[i] += len(data)
                    dst.write(data)
                    await dst.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                for w in (w1, w2):
                    w.close()
        t0 = time.monotonic()
        await asyncio.gather(pump(r1, w2, 0), pump(r2, w1, 1))
        self.active_pipes -= 1
        log.info("session %s closed after %.0fs, %.1f MB", sid, time.monotonic() - t0,
                 sum(moved) / 1e6)


async def main_async(cfg):
    relay = Relay(cfg)
    server = await asyncio.start_server(relay.handle, host=cfg.get("bind", "0.0.0.0"),
                                        port=int(cfg.get("port", 443)))
    log.info("RemoteDesk relay listening on port %s (relay key %s)", cfg.get("port", 443),
             "required" if relay.relay_key else "NOT set")
    async with server:
        await server.serve_forever()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay.json"))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        with open(args.config) as f:
            cfg = json.load(f)
    except OSError:
        cfg = {"port": 443, "relay_key": secrets.token_urlsafe(12)}
        with open(args.config, "w") as f:
            json.dump(cfg, f, indent=2)
        log.info("created %s with a new relay key: %s", args.config, cfg["relay_key"])
    cfg.setdefault("data_dir", os.path.dirname(os.path.abspath(args.config)))
    asyncio.run(main_async(cfg))


if __name__ == "__main__":
    main()
