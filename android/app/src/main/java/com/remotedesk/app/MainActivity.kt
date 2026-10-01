package com.remotedesk.app

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.os.Bundle
import android.view.View
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import org.json.JSONArray
import org.json.JSONObject
import kotlin.concurrent.thread

/** Connect screen: laptop address, port, password, recent laptops. */
class MainActivity : Activity() {
    private lateinit var hostField: EditText
    private lateinit var relayField: EditText
    private lateinit var passField: EditText
    private lateinit var remember: CheckBox
    private lateinit var connectBtn: Button
    private lateinit var status: TextView
    private lateinit var recent: LinearLayout

    private val prefs by lazy { getSharedPreferences("remotedesk", Context.MODE_PRIVATE) }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        hostField = findViewById(R.id.host)
        relayField = findViewById(R.id.relay)
        relayField.setText(prefs.getString("relay", ""))
        passField = findViewById(R.id.password)
        remember = findViewById(R.id.remember)
        connectBtn = findViewById(R.id.connect)
        status = findViewById(R.id.status)
        recent = findViewById(R.id.recent)
        connectBtn.setOnClickListener { connect() }
        val hosts = savedHosts()
        if (hosts.length() > 0) fill(hosts.getJSONObject(0))
    }

    override fun onResume() {
        super.onResume()
        connectBtn.isEnabled = true
        showRecent()
    }

    private fun savedHosts(): JSONArray = try {
        JSONArray(prefs.getString("hosts", "[]"))
    } catch (_: Exception) { JSONArray() }

    /** Saved entries are keyed by the bare ID (or the address as typed). */
    private fun keyOf(target: String) = Ids.normalize(target) ?: target.trim()
    private fun display(key: String) = if (Ids.normalize(key) != null) Ids.format(key) else key

    private fun findSaved(target: String): JSONObject? {
        val k = keyOf(target)
        val a = savedHosts()
        for (i in 0 until a.length()) if (a.getJSONObject(i).optString("host") == k) return a.getJSONObject(i)
        return null
    }

    private fun fill(h: JSONObject) {
        hostField.setText(display(h.optString("host")))
    }

    private fun showRecent() {
        recent.removeAllViews()
        val a = savedHosts()
        findViewById<View>(R.id.recentLabel).visibility = if (a.length() > 0) View.VISIBLE else View.GONE
        for (i in 0 until a.length()) {
            val h = a.getJSONObject(i)
            val b = Button(this)
            b.isAllCaps = false
            val remembered = h.optString("key").isNotEmpty()
            b.text = display(h.optString("host")) + (if (remembered) "   (password saved)" else "")
            b.setOnClickListener { fill(h); passField.setText(""); if (remembered) connect() }
            b.setOnLongClickListener { forget(h.optString("host")); true }
            recent.addView(b)
        }
    }

    private fun forget(host: String) {
        val a = savedHosts()
        val out = JSONArray()
        for (i in 0 until a.length()) if (a.getJSONObject(i).optString("host") != host) out.put(a.getJSONObject(i))
        prefs.edit().putString("hosts", out.toString()).apply()
        showRecent()
        status.text = "Forgot ${display(host)}"
    }

    private fun save(conn: RdConnection) {
        val k = keyOf(conn.target)
        val entry = JSONObject().put("host", k)
        if (remember.isChecked) entry.put("salt", conn.salt).put("key", conn.keyHex)
        val out = JSONArray().put(entry)
        val a = savedHosts()
        for (i in 0 until a.length()) {
            val h = a.getJSONObject(i)
            if (h.optString("host") != k && out.length() < 10) out.put(h)
        }
        prefs.edit().putString("hosts", out.toString()).putString("relay", conn.relay).apply()
    }

    private fun connect() {
        val target = hostField.text.toString().trim()
        val relay = relayField.text.toString().trim()
        val pw = passField.text.toString()
        if (target.isEmpty()) { showError("Enter the laptop ID"); return }
        val saved = findSaved(target)
        connectBtn.isEnabled = false
        status.setTextColor(Color.rgb(71, 85, 105))
        status.text = "Connecting to $target…"
        thread {
            val c = RdConnection(target, relay)
            try {
                c.connect(pw.ifEmpty { null },
                    saved?.optString("key")?.ifEmpty { null },
                    saved?.optString("salt")?.ifEmpty { null })
                runOnUiThread {
                    save(c)
                    passField.setText("")
                    status.text = ""
                    Session.conn = c
                    startActivity(Intent(this, ViewerActivity::class.java))
                }
            } catch (e: NeedPasswordException) {
                runOnUiThread { showError("Enter the password") }
            } catch (e: AuthException) {
                runOnUiThread { showError(e.message ?: "Login failed") }
            } catch (e: ConnectFailedException) {
                runOnUiThread { showError((e.message ?: "Can't connect") + "\n\nIs the laptop on, with RemoteDesk Host running?") }
            } catch (e: Exception) {
                runOnUiThread { showError("Connection failed: ${e.message ?: e.javaClass.simpleName}") }
            }
        }
    }

    private fun showError(msg: String) {
        connectBtn.isEnabled = true
        status.setTextColor(Color.rgb(185, 28, 28))
        status.text = msg
    }
}
