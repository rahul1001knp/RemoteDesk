package com.remotedesk.app

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path
import android.text.InputType
import android.view.HapticFeedbackConstants
import android.view.KeyEvent
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.view.inputmethod.BaseInputConnection
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputConnection
import android.view.inputmethod.InputMethodManager
import kotlin.math.abs
import kotlin.math.hypot
import kotlin.math.max
import kotlin.math.min

/**
 * Shows the remote screen and turns touches into mouse actions.
 *
 * Trackpad mode (default, best on phones):
 *   1 finger move = move pointer | tap = left click | long-press then move = drag
 *   2 finger tap = right click   | 2 finger move = scroll | pinch = zoom (pointer is followed)
 * Touch mode (good on tablets):
 *   tap = click there | drag = drag | long-press = right click | 2 fingers = scroll / pinch-zoom
 */
@SuppressLint("ViewConstructor")
class RemoteView(ctx: Context, private val sink: InputSink) : View(ctx) {

    interface InputSink {
        val conn: RdConnection?
        fun key(code: String, down: Boolean)
        fun text(s: String)
    }

    var trackpadMode = true
        set(v) { field = v; invalidate() }
    var statusText = ""
        set(v) { field = v; invalidate() }

    private var bmp: Bitmap? = null
    private var iw = 0
    private var ih = 0
    private var zoom = 1f
    private var tx = 0f
    private var ty = 0f

    // pointer position, normalised 0..1 on the remote screen
    private var curX = 0.5f
    private var curY = 0.5f
    private var remoteVisible = false

    private val density = resources.displayMetrics.density
    private val slop = ViewConfiguration.get(ctx).scaledTouchSlop.toFloat()
    private val bmpPaint = Paint(Paint.FILTER_BITMAP_FLAG)
    private val curFill = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.WHITE }
    private val curStroke = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.BLACK; style = Paint.Style.STROKE; strokeWidth = 1.2f * density
    }
    private val textPaint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = Color.rgb(251, 191, 36); textSize = 15 * density
    }
    private val cursorPath = Path().apply {
        val d = density
        moveTo(0f, 0f); lineTo(0f, 17 * d); lineTo(4.5f * d, 13 * d); lineTo(7.5f * d, 19.5f * d)
        lineTo(10f * d, 18.5f * d); lineTo(7f * d, 12f * d); lineTo(12.5f * d, 12f * d); close()
    }

    init {
        isFocusable = true
        isFocusableInTouchMode = true
        setBackgroundColor(Color.BLACK)
    }

    // ------------------------------------------------------------ frames
    fun setFrame(b: Bitmap) {
        val sizeChanged = b.width != iw || b.height != ih
        bmp = b
        iw = b.width
        ih = b.height
        if (sizeChanged) resetView()
        invalidate()
    }

    fun setRemoteCursor(x: Float, y: Float, visible: Boolean) {
        remoteVisible = visible
        if (visible && !touching) { curX = x; curY = y }
        invalidate()
    }

    private fun fitScale() = if (iw == 0 || width == 0) 1f else min(width / iw.toFloat(), height / ih.toFloat())
    private fun scale() = fitScale() * zoom

    fun resetView() {
        zoom = 1f
        clampTranslate(true)
        invalidate()
    }

    private fun clampTranslate(center: Boolean = false) {
        val s = scale()
        val dw = iw * s
        val dh = ih * s
        tx = if (dw <= width || center) (width - dw) / 2 else tx.coerceIn(width - dw, 0f)
        ty = if (dh <= height || center) (height - dh) / 2 else ty.coerceIn(height - dh, 0f)
    }

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        if (zoom <= 1f) clampTranslate(true) else clampTranslate()
    }

    private fun toNorm(vx: Float, vy: Float): Pair<Float, Float> {
        if (iw == 0) return Pair(0.5f, 0.5f)
        val s = scale()
        return Pair(((vx - tx) / s / iw).coerceIn(0f, 1f), ((vy - ty) / s / ih).coerceIn(0f, 1f))
    }

    override fun onDraw(canvas: Canvas) {
        val b = bmp
        if (b != null) {
            val s = scale()
            canvas.save()
            canvas.translate(tx, ty)
            canvas.scale(s, s)
            canvas.drawBitmap(b, 0f, 0f, bmpPaint)
            canvas.restore()
            if (trackpadMode || remoteVisible) {
                val s2 = scale()
                canvas.save()
                canvas.translate(tx + curX * iw * s2, ty + curY * ih * s2)
                canvas.drawPath(cursorPath, curFill)
                canvas.drawPath(cursorPath, curStroke)
                canvas.restore()
            }
        }
        if (statusText.isNotEmpty()) canvas.drawText(statusText, 12 * density, height - 16 * density, textPaint)
    }

    // ------------------------------------------------------------- touch
    private var touching = false
    private var downTime = 0L
    private var downX = 0f
    private var downY = 0f
    private var lastX = 0f
    private var lastY = 0f
    private var maxPointers = 0
    private var moved = false
    private var dragging = false
    private var longFired = false
    private var ignoreSingle = false
    private var twoMode = 0            // 0 undecided, 1 scroll, 2 pinch/pan
    private var twoStartSpan = 0f
    private var lastSpan = 0f
    private var twoStartFx = 0f
    private var twoStartFy = 0f
    private var lastFx = 0f
    private var lastFy = 0f
    private var scrollAccX = 0f
    private var scrollAccY = 0f

    private val longPress = Runnable {
        if (touching && !moved && maxPointers == 1) {
            longFired = true
            performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
            val c = sink.conn ?: return@Runnable
            if (trackpadMode) {
                dragging = true                      // hold left button; moving now drags
                c.button(0, true, curX, curY)
            } else {
                val (nx, ny) = toNorm(downX, downY)  // touch mode: long-press = right click
                c.button(2, true, nx, ny)
                c.button(2, false, nx, ny)
            }
        }
    }

    @SuppressLint("ClickableViewAccessibility")
    override fun onTouchEvent(e: MotionEvent): Boolean {
        val c = sink.conn
        when (e.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                touching = true
                downTime = e.eventTime
                downX = e.x; downY = e.y; lastX = e.x; lastY = e.y
                maxPointers = 1
                moved = false; dragging = false; longFired = false; ignoreSingle = false
                postDelayed(longPress, 450)
            }
            MotionEvent.ACTION_POINTER_DOWN -> {
                maxPointers = max(maxPointers, e.pointerCount)
                removeCallbacks(longPress)
                if (e.pointerCount == 2) startTwo(e)
            }
            MotionEvent.ACTION_MOVE -> {
                if (e.pointerCount >= 2) {
                    moveTwo(e)
                } else if (!ignoreSingle && maxPointers == 1) {
                    val dx = e.x - lastX
                    val dy = e.y - lastY
                    if (!moved && hypot(e.x - downX, e.y - downY) > slop) {
                        moved = true
                        removeCallbacks(longPress)
                        if (!trackpadMode && !dragging && !longFired) {
                            dragging = true
                            val (nx, ny) = toNorm(downX, downY)
                            c?.button(0, true, nx, ny)
                        }
                    }
                    if (moved) {
                        if (trackpadMode) moveCursorBy(dx, dy)
                        else {
                            val (nx, ny) = toNorm(e.x, e.y)
                            curX = nx; curY = ny
                            c?.move(nx, ny)
                        }
                    }
                    lastX = e.x; lastY = e.y
                }
            }
            MotionEvent.ACTION_POINTER_UP -> {
                if (e.pointerCount == 2) ignoreSingle = true   // a finger left; ignore the rest
            }
            MotionEvent.ACTION_UP -> {
                removeCallbacks(longPress)
                val dur = e.eventTime - downTime
                if (maxPointers >= 2) {
                    if (twoMode == 0 && dur < 350) rightClick()
                    if (dragging) { c?.button(0, false); dragging = false }
                } else if (dragging) {
                    if (trackpadMode) c?.button(0, false)
                    else { val (nx, ny) = toNorm(e.x, e.y); c?.button(0, false, nx, ny) }
                    dragging = false
                } else if (!moved && !longFired && dur < 400) {
                    leftClick(e.x, e.y)
                }
                touching = false
            }
            MotionEvent.ACTION_CANCEL -> {
                removeCallbacks(longPress)
                if (dragging) { c?.button(0, false); dragging = false }
                touching = false
            }
        }
        return true
    }

    private fun leftClick(vx: Float, vy: Float) {
        val c = sink.conn ?: return
        if (trackpadMode) {
            c.button(0, true, curX, curY); c.button(0, false)
        } else {
            val (nx, ny) = toNorm(vx, vy)
            curX = nx; curY = ny
            c.button(0, true, nx, ny); c.button(0, false, nx, ny)
        }
        invalidate()
    }

    private fun rightClick() {
        val c = sink.conn ?: return
        if (trackpadMode) {
            c.button(2, true, curX, curY); c.button(2, false)
        } else {
            val (nx, ny) = toNorm(twoStartFx, twoStartFy)
            c.button(2, true, nx, ny); c.button(2, false, nx, ny)
        }
    }

    private fun moveCursorBy(dx: Float, dy: Float) {
        if (iw == 0) return
        val s = scale()
        val sens = 1.5f
        curX = (curX + dx * sens / (iw * s)).coerceIn(0f, 1f)
        curY = (curY + dy * sens / (ih * s)).coerceIn(0f, 1f)
        sink.conn?.move(curX, curY)
        followCursor()
        invalidate()
    }

    /** When zoomed in, pan so the pointer stays on screen. */
    private fun followCursor() {
        if (zoom <= 1.01f) return
        val s = scale()
        val vx = tx + curX * iw * s
        val vy = ty + curY * ih * s
        val mx = width * 0.15f
        val my = height * 0.15f
        if (vx < mx) tx += mx - vx
        if (vx > width - mx) tx -= vx - (width - mx)
        if (vy < my) ty += my - vy
        if (vy > height - my) ty -= vy - (height - my)
        clampTranslate()
    }

    private fun span(e: MotionEvent) = hypot(e.getX(0) - e.getX(1), e.getY(0) - e.getY(1))

    private fun startTwo(e: MotionEvent) {
        if (dragging) { sink.conn?.button(0, false); dragging = false }
        twoMode = 0
        twoStartSpan = span(e); lastSpan = twoStartSpan
        twoStartFx = (e.getX(0) + e.getX(1)) / 2; twoStartFy = (e.getY(0) + e.getY(1)) / 2
        lastFx = twoStartFx; lastFy = twoStartFy
        scrollAccX = 0f; scrollAccY = 0f
    }

    private fun moveTwo(e: MotionEvent) {
        val sp = span(e)
        val fx = (e.getX(0) + e.getX(1)) / 2
        val fy = (e.getY(0) + e.getY(1)) / 2
        if (twoMode == 0) {
            if (abs(sp - twoStartSpan) > slop * 2.5f) twoMode = 2
            else if (hypot(fx - twoStartFx, fy - twoStartFy) > slop) twoMode = 1
        }
        if (twoMode == 2 && lastSpan > 0f && iw > 0) {
            val s = scale()
            val ix = (lastFx - tx) / s           // image point under the fingers
            val iy = (lastFy - ty) / s
            zoom = (zoom * sp / lastSpan).coerceIn(1f, 6f)
            val s2 = scale()
            tx = fx - ix * s2
            ty = fy - iy * s2
            clampTranslate()
            invalidate()
        } else if (twoMode == 1) {
            // natural scrolling: fingers down = content down = wheel up
            scrollAccY += (fy - lastFy) * 3f
            scrollAccX += (fx - lastFx) * 3f
            val c = sink.conn
            if (abs(scrollAccY) >= 40f) { c?.wheel(0, scrollAccY.toInt()); scrollAccY = 0f }
            if (abs(scrollAccX) >= 40f) { c?.wheel(-scrollAccX.toInt(), 0); scrollAccX = 0f }
        }
        lastSpan = sp; lastFx = fx; lastFy = fy
    }

    // ---------------------------------------------------------- keyboard
    private var keyboardShown = false

    fun toggleKeyboard() {
        val imm = context.getSystemService(Context.INPUT_METHOD_SERVICE) as InputMethodManager
        if (keyboardShown) {
            imm.hideSoftInputFromWindow(windowToken, 0)
        } else {
            requestFocus()
            imm.restartInput(this)
            imm.showSoftInput(this, InputMethodManager.SHOW_IMPLICIT)
        }
        keyboardShown = !keyboardShown
    }

    override fun onCheckIsTextEditor() = true

    override fun onCreateInputConnection(outAttrs: EditorInfo): InputConnection {
        // "visible password" stops most keyboards from composing words / autocorrecting,
        // so every character is committed immediately.
        outAttrs.inputType = InputType.TYPE_CLASS_TEXT or
            InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
        outAttrs.imeOptions = EditorInfo.IME_FLAG_NO_EXTRACT_UI or
            EditorInfo.IME_FLAG_NO_FULLSCREEN or EditorInfo.IME_ACTION_NONE
        return object : BaseInputConnection(this, false) {
            private var composing = ""

            override fun commitText(text: CharSequence?, newCursorPosition: Int): Boolean {
                composing = ""
                val s = text?.toString() ?: return true
                if (s.isNotEmpty()) sink.text(s)
                return true
            }

            override fun setComposingText(text: CharSequence?, newCursorPosition: Int): Boolean {
                composing = text?.toString() ?: ""   // keyboards that insist on composing
                return true
            }

            override fun finishComposingText(): Boolean {
                if (composing.isNotEmpty()) sink.text(composing)
                composing = ""
                return true
            }

            override fun deleteSurroundingText(beforeLength: Int, afterLength: Int): Boolean {
                repeat(beforeLength.coerceIn(0, 50)) { sink.key("Backspace", true); sink.key("Backspace", false) }
                return true
            }

            override fun performEditorAction(actionCode: Int): Boolean {
                sink.key("Enter", true); sink.key("Enter", false)
                return true
            }
        }
    }

    override fun onKeyDown(keyCode: Int, event: KeyEvent): Boolean {
        if (keyCode == KeyEvent.KEYCODE_BACK) return super.onKeyDown(keyCode, event)
        val code = KeyMap.code(keyCode)
        if (code != null) { sink.key(code, true); return true }
        val u = event.unicodeChar
        if (u > 0) { sink.text(String(Character.toChars(u))); return true }
        return super.onKeyDown(keyCode, event)
    }

    override fun onKeyUp(keyCode: Int, event: KeyEvent): Boolean {
        if (keyCode == KeyEvent.KEYCODE_BACK) return super.onKeyUp(keyCode, event)
        val code = KeyMap.code(keyCode)
        if (code != null) { sink.key(code, false); return true }
        return event.unicodeChar > 0 || super.onKeyUp(keyCode, event)
    }
}

/** Android key codes -> protocol key codes (browser KeyboardEvent.code names). */
object KeyMap {
    private val map = HashMap<Int, String>().apply {
        for (i in 0 until 26) put(KeyEvent.KEYCODE_A + i, "Key" + ('A' + i))
        for (i in 0..9) {
            put(KeyEvent.KEYCODE_0 + i, "Digit$i")
            put(KeyEvent.KEYCODE_NUMPAD_0 + i, "Numpad$i")
        }
        for (i in 0 until 12) put(KeyEvent.KEYCODE_F1 + i, "F${i + 1}")
        put(KeyEvent.KEYCODE_ENTER, "Enter"); put(KeyEvent.KEYCODE_NUMPAD_ENTER, "NumpadEnter")
        put(KeyEvent.KEYCODE_DEL, "Backspace"); put(KeyEvent.KEYCODE_FORWARD_DEL, "Delete")
        put(KeyEvent.KEYCODE_TAB, "Tab"); put(KeyEvent.KEYCODE_SPACE, "Space")
        put(KeyEvent.KEYCODE_ESCAPE, "Escape")
        put(KeyEvent.KEYCODE_DPAD_LEFT, "ArrowLeft"); put(KeyEvent.KEYCODE_DPAD_RIGHT, "ArrowRight")
        put(KeyEvent.KEYCODE_DPAD_UP, "ArrowUp"); put(KeyEvent.KEYCODE_DPAD_DOWN, "ArrowDown")
        put(KeyEvent.KEYCODE_MOVE_HOME, "Home"); put(KeyEvent.KEYCODE_MOVE_END, "End")
        put(KeyEvent.KEYCODE_PAGE_UP, "PageUp"); put(KeyEvent.KEYCODE_PAGE_DOWN, "PageDown")
        put(KeyEvent.KEYCODE_INSERT, "Insert")
        put(KeyEvent.KEYCODE_SHIFT_LEFT, "ShiftLeft"); put(KeyEvent.KEYCODE_SHIFT_RIGHT, "ShiftRight")
        put(KeyEvent.KEYCODE_CTRL_LEFT, "ControlLeft"); put(KeyEvent.KEYCODE_CTRL_RIGHT, "ControlRight")
        put(KeyEvent.KEYCODE_ALT_LEFT, "AltLeft"); put(KeyEvent.KEYCODE_ALT_RIGHT, "AltRight")
        put(KeyEvent.KEYCODE_META_LEFT, "MetaLeft"); put(KeyEvent.KEYCODE_META_RIGHT, "MetaRight")
        put(KeyEvent.KEYCODE_CAPS_LOCK, "CapsLock")
        put(KeyEvent.KEYCODE_MINUS, "Minus"); put(KeyEvent.KEYCODE_EQUALS, "Equal")
        put(KeyEvent.KEYCODE_LEFT_BRACKET, "BracketLeft"); put(KeyEvent.KEYCODE_RIGHT_BRACKET, "BracketRight")
        put(KeyEvent.KEYCODE_BACKSLASH, "Backslash"); put(KeyEvent.KEYCODE_SEMICOLON, "Semicolon")
        put(KeyEvent.KEYCODE_APOSTROPHE, "Quote"); put(KeyEvent.KEYCODE_GRAVE, "Backquote")
        put(KeyEvent.KEYCODE_COMMA, "Comma"); put(KeyEvent.KEYCODE_PERIOD, "Period")
        put(KeyEvent.KEYCODE_SLASH, "Slash")
    }

    fun code(keyCode: Int): String? = map[keyCode]

    /** Physical key for a single typed character (used with sticky Ctrl/Alt/Win). */
    fun codeForChar(ch: Char): String? = when {
        ch in 'a'..'z' -> "Key" + ch.uppercaseChar()
        ch in 'A'..'Z' -> "Key$ch"
        ch in '0'..'9' -> "Digit$ch"
        ch == ' ' -> "Space"
        ch == '\n' -> "Enter"
        else -> null
    }

    val modifiers = setOf("ShiftLeft", "ShiftRight", "ControlLeft", "ControlRight",
        "AltLeft", "AltRight", "MetaLeft", "MetaRight")
}
