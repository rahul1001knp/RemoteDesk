package com.remotedesk.app

import android.app.Activity
import android.app.AlertDialog
import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.View
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.widget.Button
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import org.json.JSONObject

/** Holds the logged-in connection while switching from MainActivity. */
object Session {
    var conn: RdConnection? = null
}

class ViewerActivity : Activity(), RdConnection.Listener, RemoteView.InputSink {

    override var conn: RdConnection? = null
    private lateinit var remote: RemoteView
    private lateinit var toolbar: LinearLayout
    private lateinit var stats: TextView
    private lateinit var modeBtn: Button
    private val ui = Handler(Looper.getMainLooper())
    private val sticky = LinkedHashSet<String>()
    private val stickyButtons = HashMap<String, Button>()
    private var frames = 0
    private var lastBytes = 0L
    private var latencyMs = -1L
    private var monitor = 0
    private var qualityIdx = 1

    private val qualities = arrayOf(
        Triple("Low - saves data", 35, 0.5),
        Triple("Medium", 55, 0.75),
        Triple("High", 70, 1.0),
        Triple("Best", 85, 1.0),
    )

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val c = Session.conn
        if (c == null || c.closed) { finish(); return }
        conn = c
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        val root = FrameLayout(this)
        remote = RemoteView(this, this)
        root.addView(remote, FrameLayout.LayoutParams(MATCH_PARENT, MATCH_PARENT))
        root.addView(buildToolbar(), FrameLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT, Gravity.TOP))
        root.addView(buildMenuToggle(), FrameLayout.LayoutParams(dp(44), dp(44), Gravity.TOP or Gravity.END).apply {
            topMargin = dp(52); rightMargin = dp(8)
        })
        setContentView(root)
        goImmersive()

        c.startReader(this)
        sendSettings(start = true)
        ui.post(statsTick)
        remote.requestFocus()
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    // ----------------------------------------------------------- toolbar
    private fun buildToolbar(): View {
        toolbar = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.argb(215, 15, 23, 42))
        }
        val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        fun btn(label: String, onClick: (Button) -> Unit): Button {
            val b = Button(this, null, android.R.attr.buttonStyleSmall)
            b.text = label
            b.isAllCaps = false
            b.setTextColor(Color.WHITE)
            b.background = GradientDrawable().apply { cornerRadius = dp(6).toFloat(); setColor(Color.argb(255, 51, 65, 85)) }
            b.minWidth = dp(44); b.minHeight = dp(38); b.minimumHeight = dp(38)
            b.setPadding(dp(10), 0, dp(10), 0)
            b.isFocusable = false
            b.setOnClickListener { onClick(b) }
            row.addView(b, LinearLayout.LayoutParams(WRAP_CONTENT, dp(38)).apply { setMargins(dp(3), dp(4), dp(3), dp(4)) })
            return b
        }
        btn("⌨ Keyboard") { remote.toggleKeyboard() }
        modeBtn = btn("Mode: Trackpad") { toggleMode() }
        btn("Esc") { tap("Escape") }
        btn("Tab") { tap("Tab") }
        for ((label, code) in listOf("Ctrl" to "ControlLeft", "Alt" to "AltLeft", "Shift" to "ShiftLeft", "Win" to "MetaLeft")) {
            stickyButtons[code] = btn(label) { toggleSticky(code) }
        }
        btn("Del") { tap("Delete") }
        btn("←") { tap("ArrowLeft") }
        btn("↑") { tap("ArrowUp") }
        btn("↓") { tap("ArrowDown") }
        btn("→") { tap("ArrowRight") }
        btn("Alt+Tab") { conn?.combo("AltLeft", "Tab") }
        btn("Start menu") { conn?.combo("MetaLeft") }
        btn("Task Mgr") { conn?.combo("ControlLeft", "ShiftLeft", "Escape") }
        btn("Copy") { conn?.combo("ControlLeft", "KeyC") }
        btn("Paste") { conn?.combo("ControlLeft", "KeyV") }
        btn("Undo") { conn?.combo("ControlLeft", "KeyZ") }
        btn("Lock PC") { conn?.combo("MetaLeft", "KeyL") }
        btn("Screen") { chooseMonitor() }
        btn("Quality") { chooseQuality() }
        btn("Fit") { remote.resetView() }
        btn("Disconnect") { confirmDisconnect() }

        toolbar.addView(HorizontalScrollView(this).apply {
            isHorizontalScrollBarEnabled = false
            addView(row)
        })
        stats = TextView(this).apply {
            setTextColor(Color.rgb(148, 163, 184)); textSize = 11f
            setPadding(dp(8), 0, dp(8), dp(4))
        }
        toolbar.addView(stats)
        return toolbar
    }

    private fun buildMenuToggle(): View = TextView(this).apply {
        text = "☰"
        textSize = 20f
        gravity = Gravity.CENTER
        setTextColor(Color.WHITE)
        background = GradientDrawable().apply { shape = GradientDrawable.OVAL; setColor(Color.argb(150, 15, 23, 42)) }
        setOnClickListener {
            toolbar.visibility = if (toolbar.visibility == View.VISIBLE) View.GONE else View.VISIBLE
            (layoutParams as FrameLayout.LayoutParams).topMargin =
                if (toolbar.visibility == View.VISIBLE) dp(52) else dp(8)
            requestLayout()
        }
    }

    private fun toggleMode() {
        remote.trackpadMode = !remote.trackpadMode
        modeBtn.text = if (remote.trackpadMode) "Mode: Trackpad" else "Mode: Touch"
        Toast.makeText(this, if (remote.trackpadMode)
            "Trackpad: drag to move pointer, tap to click, 2-finger tap = right click"
        else "Touch: tap where you want to click, long-press = right click", Toast.LENGTH_LONG).show()
    }

    // ----------------------------------------------- keys (sticky modifiers)
    private fun toggleSticky(code: String) {
        val c = conn ?: return
        if (sticky.remove(code)) c.key(code, false) else { sticky.add(code); c.key(code, true) }
        refreshSticky()
    }

    private fun releaseSticky() {
        val c = conn
        for (code in sticky) c?.key(code, false)
        sticky.clear()
        refreshSticky()
    }

    private fun refreshSticky() {
        for ((code, b) in stickyButtons) {
            (b.background as GradientDrawable).setColor(
                if (code in sticky) Color.rgb(37, 99, 235) else Color.rgb(51, 65, 85))
        }
    }

    private fun tap(code: String) {
        key(code, true); key(code, false)
    }

    override fun key(code: String, down: Boolean) {
        val c = conn ?: return
        if (code in KeyMap.modifiers && code in sticky) return
        c.key(code, down)
        if (!down && code !in KeyMap.modifiers && sticky.isNotEmpty()) releaseSticky()
    }

    override fun text(s: String) {
        val c = conn ?: return
        if (sticky.isNotEmpty() && s.length == 1) {
            val code = KeyMap.codeForChar(s[0])
            if (code != null) {
                c.key(code, true); c.key(code, false)
                releaseSticky()
                return
            }
        }
        c.text(s)
        if (sticky.isNotEmpty()) releaseSticky()
    }

    // ---------------------------------------------------------- settings
    private fun sendSettings(start: Boolean = false) {
        val (_, q, scale) = qualities[qualityIdx]
        val dm = resources.displayMetrics
        val longSide = maxOf(dm.widthPixels, dm.heightPixels)
        conn?.settings(JSONObject()
            .put("monitor", monitor).put("quality", q).put("scale", scale).put("fps", 20)
            .put("maxw", longSide).put("maxh", longSide), start)
    }

    private fun chooseMonitor() {
        val n = conn?.monitors()?.length() ?: 1
        val names = Array(n) { "Screen ${it + 1}" }
        AlertDialog.Builder(this).setTitle("Show screen")
            .setSingleChoiceItems(names, monitor) { d, which -> monitor = which; sendSettings(); d.dismiss() }
            .show()
    }

    private fun chooseQuality() {
        AlertDialog.Builder(this).setTitle("Picture quality")
            .setSingleChoiceItems(qualities.map { it.first }.toTypedArray(), qualityIdx) { d, which ->
                qualityIdx = which; sendSettings(); d.dismiss()
            }.show()
    }

    private fun confirmDisconnect() {
        AlertDialog.Builder(this).setMessage("Disconnect from the laptop?")
            .setPositiveButton("Disconnect") { _, _ -> finish() }
            .setNegativeButton("Cancel", null).show()
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() = confirmDisconnect()

    // ------------------------------------------------------------ network
    override fun onFrame(bmp: Bitmap) {
        ui.post {
            remote.setFrame(bmp)
            frames++
            conn?.ack()
        }
    }

    override fun onMessage(m: JSONObject) {
        when (m.optString("t")) {
            "cur" -> {
                val v = m.optBoolean("v")
                val x = m.optDouble("x", 0.5).toFloat()
                val y = m.optDouble("y", 0.5).toFloat()
                ui.post { remote.setRemoteCursor(x, y, v) }
            }
            "pong" -> latencyMs = System.currentTimeMillis() - m.optLong("ts")
            "status" -> { val s = m.optString("msg"); ui.post { remote.statusText = s } }
        }
    }

    override fun onClosed(error: String?) {
        ui.post {
            if (!isFinishing) {
                Toast.makeText(this, if (error != null) "Connection lost: $error" else "Disconnected",
                    Toast.LENGTH_LONG).show()
                finish()
            }
        }
    }

    private val statsTick = object : Runnable {
        override fun run() {
            val c = conn ?: return
            val b = c.bytesIn
            val lat = if (latencyMs >= 0) " · ${latencyMs} ms" else ""
            stats.text = "$frames fps · ${(b - lastBytes) / 1024} KB/s$lat · ${c.info.optString("name")}"
            frames = 0
            lastBytes = b
            c.ping()
            ui.postDelayed(this, 1000)
        }
    }

    private fun goImmersive() {
        if (Build.VERSION.SDK_INT >= 30) {
            window.insetsController?.let {
                it.hide(WindowInsets.Type.statusBars() or WindowInsets.Type.navigationBars())
                it.systemBarsBehavior = WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            }
        } else {
            @Suppress("DEPRECATION")
            window.decorView.systemUiVisibility = (View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                or View.SYSTEM_UI_FLAG_FULLSCREEN or View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                or View.SYSTEM_UI_FLAG_LAYOUT_STABLE)
        }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) goImmersive()
    }

    override fun onDestroy() {
        ui.removeCallbacksAndMessages(null)
        if (isFinishing) {
            releaseSticky()
            conn?.close()
            Session.conn = null
        }
        super.onDestroy()
    }
}
