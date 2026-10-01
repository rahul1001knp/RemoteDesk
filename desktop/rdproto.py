"""RemoteDesk wire protocol (shared by host and desktop client).

Every message on the TCP stream is:
    1 byte  type   (1 = JSON control message, 2 = JPEG frame)
    4 bytes length (big-endian, payload only)
    N bytes payload
See PROTOCOL.md for the message list.
"""
import hashlib
import hmac
import json
import os
import struct
import sys

PROTOCOL_VERSION = 2
RELAY_DEFAULT_PORT = 443
DEFAULT_PORT = 8765
PBKDF2_ITER = 200_000

MSG_JSON = 1
MSG_JPEG = 2
HEADER = struct.Struct(">BI")

MAX_CLIENT_MSG = 64 * 1024          # what the host accepts from a client
MAX_SERVER_MSG = 32 * 1024 * 1024   # what a client accepts from the host


# ------------------------------------------------------------------ framing
def pack(mtype, payload):
    return HEADER.pack(mtype, len(payload)) + payload


def pack_json(obj):
    return pack(MSG_JSON, json.dumps(obj, separators=(",", ":")).encode("utf-8"))


async def read_msg(reader, max_len):
    """asyncio reader -> (type, payload). Raises on EOF / oversize."""
    hdr = await reader.readexactly(HEADER.size)
    mtype, length = HEADER.unpack(hdr)
    if length > max_len:
        raise ValueError("message too large (%d bytes)" % length)
    return mtype, await reader.readexactly(length)


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("connection closed")
        buf += chunk
    return bytes(buf)


def read_msg_sock(sock, max_len=MAX_SERVER_MSG):
    """blocking socket -> (type, payload)."""
    mtype, length = HEADER.unpack(recv_exact(sock, HEADER.size))
    if length > max_len:
        raise ValueError("message too large (%d bytes)" % length)
    return mtype, recv_exact(sock, length)


# --------------------------------------------------------------------- auth
def derive_key(password, salt_hex, iterations=PBKDF2_ITER):
    """PBKDF2-HMAC-SHA256(password, salt) -> 32 bytes.  The host stores this,
    never the password; the client proves it knows it without sending it."""
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                               bytes.fromhex(salt_hex), iterations, 32)


def _proof(label, key, nonce_hex, cnonce_hex, fp_hex):
    msg = label + bytes.fromhex(nonce_hex) + bytes.fromhex(cnonce_hex) + bytes.fromhex(fp_hex)
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def client_proof(key, nonce_hex, cnonce_hex, fp_hex):
    """Client -> host: 'I know the password', bound to the TLS certificate the
    client actually sees, so a man-in-the-middle (e.g. the relay) can't reuse it."""
    return _proof(b"rd2-client|", key, nonce_hex, cnonce_hex, fp_hex)


def host_proof(key, nonce_hex, cnonce_hex, fp_hex):
    """Host -> client: 'I am really your laptop' (also knows the password)."""
    return _proof(b"rd2-host|", key, nonce_hex, cnonce_hex, fp_hex)


def new_salt():
    return os.urandom(16).hex()


def relay_mac(key, *parts):
    """Proofs sent to the relay server (must match relay_server.mac)."""
    return hmac.new(key.encode(), b"|".join(p.encode() for p in parts), hashlib.sha256).hexdigest()


# -------------------------------------------------------------- laptop IDs
def new_host_id():
    import secrets
    return str(100_000_000 + secrets.randbelow(900_000_000))


def normalize_id(s):
    digits = "".join(ch for ch in str(s) if not ch.isspace() and ch != "-")
    return digits if len(digits) == 9 and digits.isdigit() else None


def format_id(hid):
    return "%s %s %s" % (hid[:3], hid[3:6], hid[6:]) if hid and len(hid) == 9 else (hid or "")


def split_hostport(s, default_port):
    s = s.strip()
    if s.startswith("[") and "]" in s:                     # [ipv6]:port
        host, _, rest = s[1:].partition("]")
        return host, int(rest[1:]) if rest.startswith(":") else default_port
    if s.count(":") == 1:
        host, port = s.split(":")
        return host, int(port)
    return s, default_port


# ---------------------------------------------------------- TLS certificate
def cert_fingerprint(cert_pem_path):
    import ssl
    with open(cert_pem_path, "r", encoding="ascii") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    return hashlib.sha256(der).hexdigest()


def ensure_host_cert(directory):
    """Create (once) a self-signed certificate for the host's TLS.
    Returns (cert_path, key_path, sha256_fingerprint_hex)."""
    cert = os.path.join(directory, "host_cert.pem")
    key = os.path.join(directory, "host_key.pem")
    if not (os.path.exists(cert) and os.path.exists(key)):
        try:
            _make_cert_cryptography(cert, key)
        except ImportError:
            import subprocess   # fallback: openssl command-line tool
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                            "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", key,
                            "-out", cert, "-days", "3650", "-subj", "/CN=RemoteDesk Host"],
                           check=True, capture_output=True)
    return cert, key, cert_fingerprint(cert)


def _make_cert_cryptography(cert_path, key_path):
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    k = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "RemoteDesk Host")])
    now = datetime.datetime.now(datetime.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
         .public_key(k.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=1))
         .not_valid_after(now + datetime.timedelta(days=3650))
         .sign(k, hashes.SHA256()))
    with open(key_path, "wb") as f:
        f.write(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()))
    with open(cert_path, "wb") as f:
        f.write(c.public_bytes(serialization.Encoding.PEM))


# ------------------------------------------------------------------ storage
def app_data_dir():
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        d = os.path.join(base, "RemoteDesk")
    else:
        d = os.path.join(os.path.expanduser("~"), ".config", "remotedesk")
    os.makedirs(d, exist_ok=True)
    return d


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)
