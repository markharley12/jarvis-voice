package app.jarvisvoice.android

import android.animation.ValueAnimator
import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.RadialGradient
import android.graphics.Shader
import android.view.Gravity
import android.view.animation.LinearInterpolator
import android.widget.TextView
import app.jarvisvoice.core.Session

/**
 * The colours (v0.8, 1 Oct 2026: asked for the screen to "look a bit
 * nicer, put a bit of spice into it"). Always dark: it's mostly used with the
 * phone in a pocket or on a dashboard at night.
 */
object Palette {
    const val BG = 0xFF0B0F17.toInt()
    const val SURFACE = 0xFF151B26.toInt()
    const val SURFACE2 = 0xFF1E2635.toInt()
    const val SHEET = 0xFF111723.toInt()        // the slide-up panels
    const val LINE = 0xFF2A3344.toInt()
    const val TEXT = 0xFFE8EEF7.toInt()
    const val MUTED = 0xFF8A94A6.toInt()
    const val CYAN = 0xFF4FD1FF.toInt()
    const val VIOLET = 0xFF9D8CFF.toInt()
    const val GREEN = 0xFF4ADE80.toInt()
    const val AMBER = 0xFFFFB547.toInt()
    const val RED = 0xFFFF5C7A.toInt()
    const val YOU = 0xFF1F6FEB.toInt()          // your messages: a filled blue bubble, like most chat apps
    const val ON_ACCENT = 0xFF06121C.toInt()

    /** The orb's colour and motion for a status line. */
    enum class Motion(val periodMs: Long) { STILL(0), BREATHE(2800), PULSE(1400), FAST(750) }

    fun look(status: String, running: Boolean): Pair<Int, Motion> = when {
        !running -> MUTED to Motion.STILL
        status.startsWith("Listening") || status.startsWith("Answer:") -> CYAN to Motion.FAST
        status == Session.QUESTION_WAITING -> AMBER to Motion.PULSE
        status == Session.OFFLINE -> RED to Motion.BREATHE
        status.startsWith("Speaking") -> GREEN to Motion.PULSE
        status.startsWith("Thinking") || status.startsWith("Sending") || status.startsWith("Transcribing") ||
            status.startsWith("Checking") || status.startsWith("Compacting") -> VIOLET to Motion.FAST
        status.startsWith("Starting") -> MUTED to Motion.PULSE
        else -> CYAN to Motion.BREATHE
    }

    fun alpha(color: Int, a: Int) = (color and 0x00FFFFFF) or (a.coerceIn(0, 255) shl 24)

    fun mix(color: Int, other: Int, t: Float): Int {
        fun ch(c: Int, s: Int) = ((c shr s and 0xFF) * (1 - t) + (other shr s and 0xFF) * t).toInt() shl s
        return (0xFF shl 24) or ch(color, 16) or ch(color, 8) or ch(color, 0)
    }
}

/**
 * The big round button: Start when Jarvis is off, Talk when it's on. Its
 * colour says what Jarvis is doing, and rings ripple out while it listens,
 * thinks or speaks. A TextView underneath, so its label is ordinary text
 * (tools/ui_smoke.py taps it by "Start" and "Talk").
 */
class Orb(ctx: Context) : TextView(ctx) {
    private val dp = resources.displayMetrics.density
    private var color = Palette.MUTED
    private var motion = Palette.Motion.STILL
    private var phase = 0f
    private val fill = Paint(Paint.ANTI_ALIAS_FLAG)
    private val ring = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE }
    private val anim = ValueAnimator.ofFloat(0f, 1f).apply {
        repeatCount = ValueAnimator.INFINITE
        interpolator = LinearInterpolator()
        addUpdateListener { phase = it.animatedValue as Float; invalidate() }
    }

    init {
        gravity = Gravity.CENTER
        textSize = 20f
        letterSpacing = 0.08f
        setTextColor(Palette.TEXT)
        paint.isFakeBoldText = true
        isClickable = true
        isFocusable = true
    }

    fun show(color: Int, motion: Palette.Motion) {
        if (color == this.color && motion == this.motion) return
        this.color = color
        setTextColor(if (color == Palette.MUTED) Palette.TEXT else Palette.ON_ACCENT)
        if (motion != this.motion) {
            this.motion = motion
            anim.cancel()
            if (motion != Palette.Motion.STILL) { anim.duration = motion.periodMs; anim.start() }
            else phase = 0f
        }
        invalidate()
    }

    override fun onDraw(canvas: Canvas) {
        val cx = width / 2f
        val cy = height / 2f
        val r = minOf(width, height) / 2f * 0.6f
        if (r <= 0) return
        // Rings: two, half a period apart, growing and fading.
        if (motion != Palette.Motion.STILL) {
            ring.strokeWidth = 2.5f * dp
            for (k in 0 until 2) {
                val p = (phase + k * 0.5f) % 1f
                ring.color = Palette.alpha(color, ((1 - p) * 150).toInt())
                canvas.drawCircle(cx, cy, r * (1 + 0.6f * p), ring)
            }
        }
        // A soft glow, a little stronger at the top of each breath.
        val breath = if (motion == Palette.Motion.STILL) 0.5f else (0.5f + 0.5f * kotlin.math.sin(phase * 2 * Math.PI).toFloat())
        fill.shader = RadialGradient(cx, cy, r * 1.45f,
            intArrayOf(Palette.alpha(color, (70 + 50 * breath).toInt()), Palette.alpha(color, 0)), floatArrayOf(0.55f, 1f),
            Shader.TileMode.CLAMP)
        canvas.drawCircle(cx, cy, r * 1.45f, fill)
        // The core: lit from the top left.
        val core = if (color == Palette.MUTED) Palette.SURFACE2 else color
        fill.shader = RadialGradient(cx - r * 0.35f, cy - r * 0.4f, r * 1.6f,
            intArrayOf(Palette.mix(core, 0xFFFFFFFF.toInt(), 0.35f), core, Palette.mix(core, 0xFF000000.toInt(), 0.35f)),
            floatArrayOf(0f, 0.55f, 1f), Shader.TileMode.CLAMP)
        canvas.drawCircle(cx, cy, r, fill)
        if (color == Palette.MUTED) {
            ring.strokeWidth = 1.5f * dp
            ring.color = Palette.LINE
            canvas.drawCircle(cx, cy, r, ring)
        }
        super.onDraw(canvas)
    }

    override fun onDetachedFromWindow() {
        anim.cancel()
        super.onDetachedFromWindow()
    }
}
