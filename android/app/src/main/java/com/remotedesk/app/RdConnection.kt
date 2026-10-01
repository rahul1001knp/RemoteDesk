package com.remotedesk.app

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.IOException
import java.net.InetSocketAddress
import java.net.Socket
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.cert.X509Certificate
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import javax.crypto.Mac
import javax.crypto.SecretKeyFactory
import javax.crypto.spec.PBEKeySpec
import javax.crypto.spec.SecretKeySpec
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLSocket
import javax.net.ssl.X509TrustManager
import kotlin.concurrent.thread

/** Password hashing / challenge-response, identical to desktop/rdproto.py. */
object Crypto {
    fun hexToBytes(s: String): ByteArray =
        ByteArray(s.length / 2) { i -> s.substring(2 * i, 2 * i + 2).toInt(16).toByte() }

    fun bytesToHex(b: ByteArray): String = b.joinToString("") { "%02x".format(it) }

    fun deriveKey(password: String, saltHex: String, iterations: Int): ByteArray {
        val spec = PBEKeySpec(password.toCharArray(), hexToBytes(saltHex), iterations, 256)
        return SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256").generateSecret(spec).encoded
    }

    private fun proof(label: String, key: ByteArray, nonce: String, cnonce: String, fp: String): String {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(key, "HmacSHA256"))
        mac.update(label.toByteArray(Charsets.US_ASCII))
        mac.update(hexToBytes(nonce))
        mac.update(hexToBytes(cnonce))
        return bytesToHex(mac.doFinal(hexToBytes(fp)))
    }

    /** Proof bound to the TLS certificate we actually see (defeats a man-in-the-middle). */
    fun clientProof(key: ByteArray, nonce: String, cnonce: String, fp: String) = proof("rd2-client|", key, nonce, cnonce, fp)
    fun hostProof(key: ByteArray, nonce: String, cnonce: String, fp: String) = proof("rd2-host|", key, nonce, cnonce, fp)

    fun sha256Hex(b: ByteArray): String = bytesToHex(MessageDigest.getInstance("SHA-256").digest(b))

    fun randomHex(n: Int): String = bytesToHex(ByteArray(n).also { SecureRandom().nextBytes(it) })
}

class AuthException(msg: String) : Exception(msg)
class NeedPasswordException : Exception("Password required")
class ConnectFailedException(msg: String) : Exception(msg)

object Ids {
    /** "482 913 776" -> "482913776", or null if it isn't a laptop ID. */
    fun normalize(s: String): String? {
        val d = s.filter { !it.isWhitespace() && it != '-' }
        return if (d.length == 9 && d.all { it.isDigit() }) d else null
    }

    fun format(id: String) = if (id.length == 9) "${id.substring(0, 3)} ${id.substring(3, 6)} ${id.substring(6)}" else id

    fun hostPort(s: String, defaultPort: Int): Pair<String, Int> {
        val t = s.trim()
        if (t.startsWith("[") && t.contains("]")) {
            val host = t.substring(1, t.indexOf("]"))
            val rest = t.substring(t.indexOf("]") + 1)
            return Pair(host, if (rest.startsWith(":")) rest.substring(1).toInt() else defaultPort)
        }
        val parts = t.split(":")
        return if (parts.size == 2) Pair(parts[0], parts[1].toInt()) else Pair(t, defaultPort)
    }
}

/** Accepts any certificate: the laptop's identity is checked by the password proofs instead. */
private object AcceptAnyCert : X509TrustManager {
    override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String) {}
    override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String) {}
    override fun getAcceptedIssuers(): Array<X509Certificate> = arrayOf()
}

/** One TCP connection to a RemoteDesk host.  See PROTOCOL.md. */
class RdConnection(val target: String, val relay: String) {
    interface Listener {
        fun onFrame(bmp: Bitmap)            // called on the reader thread
        fun onMessage(m: JSONObject)        // called on the reader thread
        fun onClosed(error: String?)        // called once, on the reader thread
    }

    private var socket: Socket? = null
    private lateinit var input: DataInputStream
    private lateinit var output: DataOutputStream
    private val writer = Executors.newSingleThreadExecutor()

    @Volatile var closed = false
        private set
    @Volatile var bytesIn = 0L
    var salt: String? = null
        private set
    var keyHex: String? = null
        private set
    var info: JSONObject = JSONObject()
        private set

    /** Blocking connect + mutual login. Call from a background thread.
     *  target = 9-digit laptop ID (goes through the relay) or IP[:port] (direct). */
    fun connect(password: String?, savedKey: String?, savedSalt: String?): JSONObject {
        val raw = Socket()
        socket = raw
        try {
            val id = Ids.normalize(target)
            val tlsHost: String
            val tlsPort: Int
            if (id != null) {
                if (relay.isBlank()) throw ConnectFailedException("Enter your relay server to connect by ID")
                val (rh, rp) = Ids.hostPort(relay, 443)
                try { raw.connect(InetSocketAddress(rh, rp), 10_000) }
                catch (e: IOException) { throw ConnectFailedException("Can't reach relay $rh:$rp (${e.message})") }
                raw.soTimeout = 20_000
                // unbuffered on purpose: TLS starts right after the relay's reply
                val rin = DataInputStream(raw.getInputStream())
                val rout = DataOutputStream(raw.getOutputStream())
                readJson(rin, 4096)                                   // relay_hello
                writeJson(rout, JSONObject().put("t", "connect").put("id", id))
                val res = readJson(rin, 4096)
                if (res.optString("t") != "connected")
                    throw ConnectFailedException(res.optString("msg", "Relay refused the connection"))
                tlsHost = rh; tlsPort = rp
            } else {
                val (h, p) = Ids.hostPort(target, 8765)
                try { raw.connect(InetSocketAddress(h, p), 10_000) }
                catch (e: IOException) { throw ConnectFailedException("Can't reach $h:$p (${e.message})") }
                raw.soTimeout = 20_000
                tlsHost = h; tlsPort = p
            }
            raw.tcpNoDelay = true

            val ctx = SSLContext.getInstance("TLS")
            ctx.init(null, arrayOf(AcceptAnyCert), SecureRandom())
            val tls = ctx.socketFactory.createSocket(raw, tlsHost, tlsPort, true) as SSLSocket
            socket = tls
            try { tls.startHandshake() }
            catch (e: IOException) { throw ConnectFailedException("Secure connection failed (${e.message})") }
            val fp = Crypto.sha256Hex(tls.session.peerCertificates[0].encoded)
            input = DataInputStream(BufferedInputStream(tls.inputStream, 1 shl 16))
            output = DataOutputStream(BufferedOutputStream(tls.outputStream, 1 shl 12))

            val hello = readJson(input, 4096)
            when (hello.optString("t")) {
                "hello" -> {}
                "auth_fail" -> throw AuthException(hello.optString("msg", "Refused"))
                else -> throw AuthException("Not a RemoteDesk host")
            }
            val hostSalt = hello.getString("salt")
            salt = hostSalt
            val key = when {
                !password.isNullOrEmpty() ->
                    Crypto.deriveKey(password, hostSalt, hello.optInt("iter", 200_000))
                !savedKey.isNullOrEmpty() && savedSalt == hostSalt -> Crypto.hexToBytes(savedKey)
                else -> throw NeedPasswordException()
            }
            val nonce = hello.getString("nonce")
            val cnonce = Crypto.randomHex(16)
            writeNow(JSONObject().put("t", "auth").put("cnonce", cnonce)
                .put("mac", Crypto.clientProof(key, nonce, cnonce, fp)))
            val res = readJson(input, 1 shl 20)
            if (res.optString("t") != "auth_ok") throw AuthException(res.optString("msg", "Login failed"))
            if (!MessageDigest.isEqual(res.optString("proof").toByteArray(), Crypto.hostProof(key, nonce, cnonce, fp).toByteArray()))
                throw AuthException("Laptop identity check failed - connection may be intercepted")
            keyHex = Crypto.bytesToHex(key)
            info = res
            tls.soTimeout = 0
            return res
        } catch (e: Exception) {
            close()
            throw e
        }
    }

    fun monitors(): JSONArray = info.optJSONArray("monitors") ?: JSONArray()

    fun startReader(l: Listener) {
        thread(name = "rd-reader", isDaemon = true) {
            var err: String? = null
            try {
                while (!closed) {
                    val (type, payload) = readMsg(input, 32 shl 20)
                    bytesIn += payload.size
                    if (type == 2) {
                        val bmp = BitmapFactory.decodeByteArray(payload, 0, payload.size)
                        if (bmp != null) l.onFrame(bmp) else ack()
                    } else if (type == 1) {
                        l.onMessage(JSONObject(String(payload, Charsets.UTF_8)))
                    }
                }
            } catch (e: Exception) {
                if (!closed) err = e.message ?: e.javaClass.simpleName
            }
            close()
            l.onClosed(err)
        }
    }

    private fun readMsg(inp: DataInputStream, maxLen: Int): Pair<Int, ByteArray> {
        val type = inp.readUnsignedByte()
        val len = inp.readInt()
        if (len < 0 || len > maxLen) throw IOException("message too large")
        val buf = ByteArray(len)
        inp.readFully(buf)
        return Pair(type, buf)
    }

    private fun readJson(inp: DataInputStream, maxLen: Int): JSONObject {
        val (t, b) = readMsg(inp, maxLen)
        if (t != 1) throw IOException("unexpected message")
        return JSONObject(String(b, Charsets.UTF_8))
    }

    private fun writeJson(out: DataOutputStream, obj: JSONObject) {
        val b = obj.toString().toByteArray(Charsets.UTF_8)
        out.writeByte(1)
        out.writeInt(b.size)
        out.write(b)
        out.flush()
    }

    private fun writeNow(obj: JSONObject) {
        synchronized(this) { writeJson(output, obj) }
    }

    /** Queue a message; never blocks the calling (UI) thread. */
    fun send(obj: JSONObject) {
        if (closed) return
        try {
            writer.execute {
                try {
                    writeNow(obj)
                } catch (e: IOException) {
                    close()
                }
            }
        } catch (_: RejectedExecutionException) {
        }
    }

    fun close() {
        if (closed) return
        closed = true
        try { socket?.close() } catch (_: Exception) {}
        writer.shutdown()
    }

    // ---------------------------------------------------------------- helpers
    fun ack() = send(JSONObject().put("t", "ack"))
    fun ping() = send(JSONObject().put("t", "ping").put("ts", System.currentTimeMillis()))

    fun move(x: Float, y: Float) =
        send(JSONObject().put("t", "mm").put("x", x.toDouble()).put("y", y.toDouble()))

    fun button(b: Int, down: Boolean, x: Float? = null, y: Float? = null) {
        val m = JSONObject().put("t", "mb").put("b", b).put("d", down)
        if (x != null && y != null) m.put("x", x.toDouble()).put("y", y.toDouble())
        send(m)
    }

    fun wheel(dx: Int, dy: Int) = send(JSONObject().put("t", "wh").put("dx", dx).put("dy", dy))
    fun key(code: String, down: Boolean) = send(JSONObject().put("t", "k").put("c", code).put("d", down))
    fun text(s: String) = send(JSONObject().put("t", "txt").put("s", s))
    fun combo(vararg codes: String) = send(JSONObject().put("t", "combo").put("c", JSONArray(codes.toList())))
    fun settings(m: JSONObject, start: Boolean = false) = send(m.put("t", if (start) "start" else "settings"))
}
