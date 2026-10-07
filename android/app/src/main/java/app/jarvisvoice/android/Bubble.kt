package app.jarvisvoice.android

import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.graphics.PixelFormat
import android.provider.Settings
import android.view.Gravity
import android.view.MotionEvent
import android.view.WindowManager
import kotlin.math.abs

/**
 * The floating bubble (v0.8): a small orb over other apps while Jarvis runs
 * and its screen isn't showing, coloured and rippling like the big one. Drag
 * it anywhere; tap it to open Jarvis.
 *
 * 1 Oct 2026, on the first try (picture-in-picture): "it's a bit big,
 * let's make it a bit smaller". Android sizes a picture-in-picture window
 * itself, so this is an overlay window instead, which needs "Display over
 * other apps". Without that permission the screen falls back to
 * picture-in-picture (MainActivity.updateBubble).
 */
object FloatingBubble {
    private var app: Context? = null
    private var orb: Orb? = null
    private var params: WindowManager.LayoutParams? = null

    fun allowed(ctx: Context) = Settings.canDrawOverlays(ctx)

    /** The service started: from now on, show the bubble whenever the screen isn't. Main thread. */
    fun attach(ctx: Context) { app = ctx.applicationContext; sync() }

    /** The service stopped. Main thread. */
    fun detach() { hide(); app = null }

    /** Show or hide it for the current state. Main thread. */
    fun sync() {
        val c = app ?: return
        val want = Bus.isRunning && !Bus.screenShowing && Prefs(c).bubble && allowed(c)
        if (want) show(c) else hide()
    }

    fun status(t: String) {
        orb?.let { o -> val (color, motion) = Palette.look(t, Bus.isRunning); o.show(color, motion) }
    }

    @SuppressLint("ClickableViewAccessibility")
    private fun show(c: Context) {
        if (orb != null) return
        val wm = c.getSystemService(WindowManager::class.java)
        val dp = c.resources.displayMetrics.density
        val size = (76 * dp).toInt()
        val prefs = c.getSharedPreferences("jarvis", Context.MODE_PRIVATE)
        val p = WindowManager.LayoutParams(size, size, WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
            PixelFormat.TRANSLUCENT).apply {
            gravity = Gravity.TOP or Gravity.START
            x = prefs.getInt("bubbleX", c.resources.displayMetrics.widthPixels - size - (8 * dp).toInt())
            y = prefs.getInt("bubbleY", (c.resources.displayMetrics.heightPixels * 0.3).toInt())
            title = "JarvisBubble"
        }
        val o = Orb(c).apply { text = ""; contentDescription = "Jarvis" }
        var downX = 0f; var downY = 0f; var startX = 0; var startY = 0; var moved = false
        o.setOnTouchListener { v, e ->
            when (e.actionMasked) {
                MotionEvent.ACTION_DOWN -> { downX = e.rawX; downY = e.rawY; startX = p.x; startY = p.y; moved = false }
                MotionEvent.ACTION_MOVE -> {
                    val dx = e.rawX - downX; val dy = e.rawY - downY
                    if (abs(dx) > 12 * dp || abs(dy) > 12 * dp) moved = true
                    if (moved) { p.x = startX + dx.toInt(); p.y = startY + dy.toInt(); try { wm.updateViewLayout(v, p) } catch (_: Exception) {} }
                }
                MotionEvent.ACTION_UP -> {
                    if (moved) prefs.edit().putInt("bubbleX", p.x).putInt("bubbleY", p.y).apply()
                    else c.startActivity(Intent(c, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                }
            }
            true
        }
        try { wm.addView(o, p) } catch (_: Exception) { return }
        orb = o; params = p
        status(Bus.lastStatus)
    }

    private fun hide() {
        val o = orb ?: return
        orb = null; params = null
        try { o.context.getSystemService(WindowManager::class.java).removeView(o) } catch (_: Exception) {}
    }
}
