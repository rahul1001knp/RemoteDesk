# RemoteDesk protocol (v2)

## Framing (used everywhere)

```
[1 byte type][4 byte big-endian payload length][payload]
type 1 = JSON (UTF-8)     type 2 = JPEG image (one full frame)
```

## Relay (plain TCP, default port 443): only routing, never screen data

The relay greets every connection with `{"t":"relay_hello","v":1,"nonce":N}`. Then the peer sends one of the messages below. Here `mac(k, a, b, c) = hex(HMAC_SHA256(utf8(k), "a|b|c"))`.

**Host control connection** (kept open, ping every 25 s):

```
→ {"t":"register","id":"482913776","kproof":mac(relay_key,"rk",N,id),
   "sproof":mac(host_secret,"id",N,id) [, "secret":host_secret  only on first registration]}
← {"t":"registered"}  or  {"t":"error","code":"need_secret"|"id_taken"|"relay_key"|...}
→ {"t":"ping"}  ← {"t":"pong"}
← {"t":"incoming","sid":S}           a client wants this laptop
```

**Client:**

```
→ {"t":"connect","id":"482913776"}
← {"t":"connected"}  then the raw byte pipe starts (TLS ClientHello next)
   or {"t":"error","code":"offline"|"rate"|"busy"|"no_answer","msg":...}
```

**Host data connection** (one per incoming client):

```
→ {"t":"data","id":ID,"sid":S,"proof":mac(host_secret,"sid",N,S)}
← {"t":"paired"}  then the raw byte pipe starts (host acts as TLS server)
```

## End-to-end session (inside TLS 1.2+; the host uses a self-signed EC P-256 certificate)

Direct connections (port 8765) start TLS immediately. Relayed ones start it after `connected`/`paired`. Clients accept any certificate and authenticate the host with the proofs below instead. Here `fp` = SHA-256 of the certificate the client actually received.

```
host  → {"t":"hello","v":2,"name":"PC","salt":hex,"iter":200000,"nonce":hex16}
        key = PBKDF2_HMAC_SHA256(password_utf8, salt, iter, 32 bytes)
client→ {"t":"auth","cnonce":hex16,
         "mac":HMAC_SHA256(key, "rd2-client|" + nonce + cnonce + fp)}     (raw bytes)
host  → {"t":"auth_ok","name":..,"monitors":[{left,top,width,height}],
         "proof":HMAC_SHA256(key, "rd2-host|" + nonce + cnonce + fp)}
        or {"t":"auth_fail","msg":..}
```

The host checks `mac` using its own certificate's fingerprint. A man-in-the-middle presents a different certificate, so its fingerprint differs and both proofs fail.

## Streaming

```
client→ {"t":"start"|"settings","monitor":0,"quality":10-95,"fps":1-30,"scale":0.1-1,"maxw":px,"maxh":px}
host  → JPEG frames (only when the screen changed). Max 2 unacknowledged.
client→ {"t":"ack"}                               after drawing each frame
host  → {"t":"cur","v":bool,"x":0-1,"y":0-1}      pointer position
host  → {"t":"status","msg":".."}                 "" clears it
client→ {"t":"ping","ts":N}   host → {"t":"pong","ts":N}
```

## Input (coordinates are 0–1 within the shown monitor)

```
{"t":"mm","x","y"}                       move pointer
{"t":"mb","b":0|1|2,"d":bool,"x"?,"y"?}  button down/up (0 left, 1 middle, 2 right)
{"t":"wh","dx","dy"}                     wheel, Windows units (120 = 1 notch, +dy = up)
{"t":"k","c":"KeyA","d":bool}            key down/up, browser KeyboardEvent.code names
{"t":"txt","s":"Hello"}                  type Unicode text
{"t":"combo","c":["ControlLeft","KeyC"]} press in order, release in reverse
```
