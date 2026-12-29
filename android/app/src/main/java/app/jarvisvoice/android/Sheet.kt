package app.jarvisvoice.android

import android.app.Activity
import android.app.Dialog
import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.os.Build
import android.text.InputType
import android.text.TextUtils
import android.view.Gravity
import android.view.View
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.Window
import android.view.WindowInsets
import android.view.WindowManager
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Switch
import android.widget.TextView

/**
 * The app's building blocks in its own look (v0.8): rounded shapes, pill
 * buttons, chat bubbles. Shared by the main screen and the sheets.
 */
class Ui(private val ctx: Context) {
    val dp = ctx.resources.displayMetrics.density
    fun px(v: Int) = (v * dp).toInt()

    fun rounded(fill: Int, radiusDp: Float, stroke: Int? = null) = GradientDrawable().apply {
        setColor(fill)
        cornerRadius = radiusDp * dp
        if (stroke != null) setStroke((1.2f * dp).toInt().coerceAtLeast(1), stroke)
    }

    fun ripple(fill: Int, radiusDp: Float, stroke: Int? = null) =
        RippleDrawable(ColorStateList.valueOf(0x33FFFFFF), rounded(fill, radiusDp, stroke), null)

    fun pill(label: String, fill: Int, fg: Int, stroke: Int? = null) = Button(ctx).apply {
        text = label
        isAllCaps = false
        textSize = 14f
        setTextColor(fg)
        stateListAnimator = null
        minHeight = px(40); minimumHeight = px(40)
        minWidth = 0; minimumWidth = 0
        setPadding(px(16), px(8), px(16), px(8))
        background = ripple(fill, 22f, stroke)
    }

    /** A chat bubble: round, with one small corner pointing at who said it. */
    private fun bubble(fill: Int, mine: Boolean) = GradientDrawable().apply {
        setColor(fill)
        val r = 18 * dp
        val t = 5 * dp
        // top-left, top-right, bottom-right, bottom-left (x, y each)
        cornerRadii = if (mine) floatArrayOf(r, r, r, r, t, t, r, r) else floatArrayOf(r, r, r, r, r, r, t, t)
    }

    /**
     * One line of a conversation, messenger style: yours filled blue on the
     * right, Jarvis's grey on the left, notes small and centred, errors red.
     */
    fun message(who: String, t: String, maxWidth: Int): Pair<TextView, LinearLayout.LayoutParams> {
        val view = TextView(ctx).apply {
            text = t
            setTextIsSelectable(true)
            when (who) {
                "you" -> {
                    textSize = 15f; setTextColor(0xFFFFFFFF.toInt()); this.maxWidth = maxWidth
                    background = bubble(Palette.YOU, mine = true)
                    setPadding(px(14), px(9), px(14), px(9))
                }
                "jarvis" -> {
                    textSize = 15f; setTextColor(Palette.TEXT); this.maxWidth = maxWidth
                    background = bubble(Palette.SURFACE2, mine = false)
                    setPadding(px(14), px(9), px(14), px(9))
                }
                "error" -> {
                    text = "⚠ $t"
                    textSize = 13f; setTextColor(Palette.RED); this.maxWidth = maxWidth
                    background = rounded(Palette.alpha(Palette.RED, 24), 12f)
                    setPadding(px(12), px(6), px(12), px(6))
                }
                else -> { textSize = 12f; setTextColor(Palette.MUTED); gravity = Gravity.CENTER; setPadding(px(8), 0, px(8), 0) }
            }
        }
        val lp = LinearLayout.LayoutParams(if (who == "tool") MATCH_PARENT else WRAP_CONTENT, WRAP_CONTENT).apply {
            gravity = when (who) { "you" -> Gravity.END; "tool" -> Gravity.CENTER_HORIZONTAL; else -> Gravity.START }
            topMargin = px(if (who == "tool") 4 else 6)
            if (who == "you") marginStart = px(48) else if (who == "jarvis") marginEnd = px(48)
            bottomMargin = px(if (who == "tool") 4 else 2)
        }
        return view to lp
    }
}

/** A ScrollView that stops growing at [maxPx], so a sheet never covers the whole screen. */
private class CappedScroll(ctx: Context, private val maxPx: Int) : ScrollView(ctx) {
    override fun onMeasure(widthMeasureSpec: Int, heightMeasureSpec: Int) {
        super.onMeasure(widthMeasureSpec, MeasureSpec.makeMeasureSpec(maxPx, MeasureSpec.AT_MOST))
    }
}

/**
 * A panel that slides up from the bottom, in the app's colours: a handle,
 * a title (and Back, for the session browser), a scrolling body of cards and
 * rows, and optional buttons at the foot. Replaced the stock pop-up menus for
 * Chats, Settings, Commands and the rest (1 Oct 2026: "doesn't look
 * great... more polished and cohesive with the theme of the rest of the app").
 */
class Sheet(private val a: Activity, title: String, subtitle: String? = null, back: (() -> Unit)? = null) {
    private val ui = Ui(a)
    private fun px(v: Int) = ui.px(v)
    val dialog = Dialog(a)
    val body = LinearLayout(a).apply { orientation = LinearLayout.VERTICAL }
    private val footer = LinearLayout(a).apply { orientation = LinearLayout.HORIZONTAL; visibility = View.GONE; gravity = Gravity.END }
    private val scroll = CappedScroll(a, (a.resources.displayMetrics.heightPixels * 0.68).toInt())

    init {
        dialog.requestWindowFeature(Window.FEATURE_NO_TITLE)
        val root = LinearLayout(a).apply {
            orientation = LinearLayout.VERTICAL
            background = GradientDrawable().apply {
                setColor(Palette.SHEET)
                val r = 26 * ui.dp
                cornerRadii = floatArrayOf(r, r, r, r, 0f, 0f, 0f, 0f)
                setStroke(px(1).coerceAtLeast(1), Palette.LINE)
            }
            setPadding(px(18), px(10), px(18), px(16))
        }
        // The system bars: keep the foot of the sheet clear of the gesture bar.
        root.setOnApplyWindowInsetsListener { v, insets ->
            val bottom = if (Build.VERSION.SDK_INT >= 30)
                insets.getInsets(WindowInsets.Type.systemBars() or WindowInsets.Type.ime()).bottom
            else @Suppress("DEPRECATION") insets.systemWindowInsetBottom
            v.setPadding(px(18), px(10), px(18), px(16) + bottom)
            insets
        }
        root.addView(View(a).apply { background = ui.rounded(Palette.LINE, 2f) },
            LinearLayout.LayoutParams(px(40), px(4)).apply { gravity = Gravity.CENTER_HORIZONTAL; bottomMargin = px(12) })

        val header = LinearLayout(a).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        if (back != null) header.addView(ui.pill("‹ Back", Palette.SURFACE2, Palette.TEXT).apply {
            setOnClickListener { dismiss(); back() }
        }, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { marginEnd = px(10) })
        val titles = LinearLayout(a).apply { orientation = LinearLayout.VERTICAL }
        titles.addView(TextView(a).apply {
            text = title
            textSize = 20f
            setTextColor(Palette.TEXT)
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            maxLines = 2; ellipsize = TextUtils.TruncateAt.END
        })
        if (subtitle != null) titles.addView(TextView(a).apply {
            text = subtitle; textSize = 12f; setTextColor(Palette.MUTED); maxLines = 2; ellipsize = TextUtils.TruncateAt.END
        })
        header.addView(titles, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f))
        header.addView(ui.pill("Close", Palette.SURFACE2, Palette.MUTED).apply { setOnClickListener { dismiss() } },
            LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { marginStart = px(10) })
        root.addView(header, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { bottomMargin = px(12) })

        scroll.addView(body)
        scroll.isVerticalFadingEdgeEnabled = true
        scroll.setFadingEdgeLength(px(20))
        root.addView(scroll, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        root.addView(footer, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { topMargin = px(14) })
        dialog.setContentView(root)
        dialog.window?.apply {
            setBackgroundDrawable(ColorDrawable(0))
            setLayout(MATCH_PARENT, WRAP_CONTENT)
            setGravity(Gravity.BOTTOM)
            addFlags(WindowManager.LayoutParams.FLAG_DIM_BEHIND)
            setDimAmount(0.6f)
            setWindowAnimations(android.R.style.Animation_InputMethod)
            @Suppress("DEPRECATION")
            setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
        }
    }

    fun show(): Sheet { if (!a.isFinishing && !a.isDestroyed) dialog.show(); return this }
    fun dismiss() { if (dialog.isShowing) dialog.dismiss() }

    /** Scroll to the end (a transcript opens at its newest message). */
    fun toEnd(): Sheet { scroll.post { scroll.fullScroll(View.FOCUS_DOWN) }; return this }

    fun add(v: View, lp: LinearLayout.LayoutParams = LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT)): View {
        body.addView(v, lp); return v
    }

    /** A small capitalised heading between groups. */
    fun section(label: String) {
        add(TextView(a).apply {
            text = label.uppercase()
            textSize = 11f
            letterSpacing = 0.12f
            setTextColor(Palette.MUTED)
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        }, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply {
            topMargin = px(if (body.childCount == 0) 0 else 16); bottomMargin = px(8); marginStart = px(4)
        })
    }

    /** Plain words, e.g. an explanation above a choice. */
    fun text(t: String, color: Int = Palette.MUTED, size: Float = 14f) {
        add(TextView(a).apply { text = t; textSize = size; setTextColor(color); setLineSpacing(0f, 1.15f); setTextIsSelectable(true) },
            LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { bottomMargin = px(8); marginStart = px(4); marginEnd = px(4) })
    }

    /**
     * A tappable card: an icon in a tinted circle, a title, an optional line
     * under it, and on the right a value or a chevron. [selected] outlines it.
     * Tapping closes the sheet first unless [keepOpen]. [steps] draws a bar in
     * that many parts, filled up to [step].
     */
    fun row(title: String, subtitle: String? = null, icon: String? = null, accent: Int = Palette.CYAN,
            value: String? = null, selected: Boolean = false, chevron: Boolean = true, keepOpen: Boolean = false,
            step: Int = 0, steps: Int = 0, onClick: (() -> Unit)? = null): LinearLayout {
        val card = LinearLayout(a).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = ui.ripple(if (selected) Palette.alpha(accent, 26) else Palette.SURFACE, 16f,
                if (selected) accent else Palette.LINE)
            setPadding(px(14), px(12), px(12), px(12))
            minimumHeight = px(56)
            if (onClick != null) {
                isClickable = true
                setOnClickListener { if (!keepOpen) dismiss(); onClick() }
            }
        }
        if (icon != null) card.addView(TextView(a).apply {
            text = icon
            textSize = 17f
            gravity = Gravity.CENTER
            setTextColor(accent)
            background = GradientDrawable().apply { shape = GradientDrawable.OVAL; setColor(Palette.alpha(accent, 34)) }
        }, LinearLayout.LayoutParams(px(38), px(38)).apply { marginEnd = px(12) })
        val words = LinearLayout(a).apply { orientation = LinearLayout.VERTICAL }
        words.addView(TextView(a).apply {
            text = title
            textSize = 15f
            setTextColor(Palette.TEXT)
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
            maxLines = 3; ellipsize = TextUtils.TruncateAt.END
        })
        if (!subtitle.isNullOrBlank()) words.addView(TextView(a).apply {
            text = subtitle; textSize = 12.5f; setTextColor(Palette.MUTED); maxLines = 5; ellipsize = TextUtils.TruncateAt.END
            setPadding(0, px(2), 0, 0)
        })
        if (steps > 0) {
            val bar = LinearLayout(a).apply { orientation = LinearLayout.HORIZONTAL }
            for (i in 1..steps) bar.addView(View(a).apply {
                background = ui.rounded(if (i < step) accent else if (i == step) Palette.alpha(accent, 130) else Palette.LINE, 2f)
            }, LinearLayout.LayoutParams(0, px(4), 1f).apply { if (i < steps) marginEnd = px(4) })
            words.addView(bar, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { topMargin = px(8); marginEnd = px(8) })
        }
        card.addView(words, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f))
        when {
            value != null -> card.addView(TextView(a).apply {
                text = value; textSize = 13f; setTextColor(accent); maxLines = 1; ellipsize = TextUtils.TruncateAt.END
                maxWidth = (a.resources.displayMetrics.widthPixels * 0.38).toInt()
                gravity = Gravity.END
                setPadding(px(10), 0, px(4), 0)
            })
            selected -> card.addView(TextView(a).apply { text = "✓"; textSize = 18f; setTextColor(accent); setPadding(px(10), 0, px(4), 0) })
            chevron && onClick != null -> card.addView(TextView(a).apply { text = "›"; textSize = 22f; setTextColor(Palette.MUTED); setPadding(px(10), 0, px(4), 0) })
        }
        add(card, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { bottomMargin = px(8) })
        return card
    }

    /** A card like [row] with a switch on the right. Tapping either turns it, once: the sheet is filled again with the outcome. */
    fun switchRow(title: String, subtitle: String, on: Boolean, icon: String, accent: Int, onChange: (Boolean) -> Unit) {
        val card = row(title, subtitle, icon = icon, accent = accent)
        val switch = Switch(a).apply {
            isChecked = on
            contentDescription = title
            val states = arrayOf(intArrayOf(android.R.attr.state_checked), intArrayOf())
            thumbTintList = ColorStateList(states, intArrayOf(Palette.CYAN, Palette.MUTED))
            trackTintList = ColorStateList(states, intArrayOf(Palette.alpha(Palette.CYAN, 120), Palette.LINE))
            setOnCheckedChangeListener { v, now -> v.isEnabled = false; card.isClickable = false; onChange(now) }
        }
        card.setOnClickListener { switch.toggle() }
        card.addView(switch, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { marginStart = px(10) })
    }

    /** A row of equal tiles: an icon over a short label, for the main actions of a sheet. */
    fun tiles(vararg items: Triple<String, String, () -> Unit>, accent: Int = Palette.CYAN) {
        val row = LinearLayout(a).apply { orientation = LinearLayout.HORIZONTAL }
        items.forEachIndexed { i, (icon, label, action) ->
            val tile = LinearLayout(a).apply {
                orientation = LinearLayout.VERTICAL
                gravity = Gravity.CENTER
                background = ui.ripple(Palette.SURFACE, 16f, Palette.LINE)
                setPadding(px(4), px(12), px(4), px(10))
                isClickable = true
                setOnClickListener { dismiss(); action() }
            }
            tile.addView(TextView(a).apply {
                text = icon; textSize = 18f; gravity = Gravity.CENTER; setTextColor(accent)
                background = GradientDrawable().apply { shape = GradientDrawable.OVAL; setColor(Palette.alpha(accent, 34)) }
            }, LinearLayout.LayoutParams(px(38), px(38)))
            tile.addView(TextView(a).apply {
                text = label; textSize = 12.5f; setTextColor(Palette.TEXT); gravity = Gravity.CENTER; maxLines = 1
                setPadding(0, px(6), 0, 0)
            })
            row.addView(tile, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f).apply { if (i < items.size - 1) marginEnd = px(8) })
        }
        add(row, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { bottomMargin = px(4) })
    }

    /** A stat card: a big figure with a label, laid out two or three to a row by [stats]. */
    fun stats(vararg items: Pair<String, String>, accent: Int = Palette.CYAN) {
        val row = LinearLayout(a).apply { orientation = LinearLayout.HORIZONTAL }
        items.forEachIndexed { i, (figure, label) ->
            val card = LinearLayout(a).apply {
                orientation = LinearLayout.VERTICAL
                background = ui.rounded(Palette.SURFACE, 16f, Palette.LINE)
                setPadding(px(14), px(12), px(14), px(12))
            }
            card.addView(TextView(a).apply { text = figure; textSize = 22f; setTextColor(accent); typeface = Typeface.create("sans-serif-medium", Typeface.BOLD) })
            card.addView(TextView(a).apply { text = label; textSize = 12f; setTextColor(Palette.MUTED) })
            row.addView(card, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f).apply { if (i < items.size - 1) marginEnd = px(8) })
        }
        add(row, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { bottomMargin = px(8) })
    }

    /** A conversation in bubbles, as on the main screen. */
    fun conversation(lines: List<Pair<String, String>>) {
        val max = (a.resources.displayMetrics.widthPixels * 0.78).toInt()
        for ((who, t) in lines) { val (v, lp) = ui.message(who, t, max); body.addView(v, lp) }
    }

    /** A text box in the app's style. */
    fun input(value: String, hint: String, description: String, uri: Boolean = false): EditText {
        val box = EditText(a).apply {
            setText(value)
            this.hint = hint
            contentDescription = description
            setTextColor(Palette.TEXT)
            setHintTextColor(Palette.MUTED)
            textSize = 15f
            isSingleLine = true
            // CLASS_TEXT is what makes it typeable: the URI variation on its
            // own is "no input class", so no keyboard opened (v0.1, 24 Sep).
            inputType = InputType.TYPE_CLASS_TEXT or
                (if (uri) InputType.TYPE_TEXT_VARIATION_URI else InputType.TYPE_TEXT_FLAG_CAP_SENTENCES)
            background = ui.rounded(Palette.SURFACE2, 16f, Palette.alpha(Palette.CYAN, 90))
            setPadding(px(16), px(14), px(16), px(14))
        }
        add(box, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { bottomMargin = px(4) })
        return box
    }

    /** Buttons at the foot, right-aligned; the last is the main one. Tapping closes the sheet unless [keepOpen]. */
    fun buttons(vararg items: Pair<String, () -> Unit>, danger: Boolean = false, keepOpen: Boolean = false) {
        footer.visibility = View.VISIBLE
        items.forEachIndexed { i, (label, action) ->
            val main = i == items.size - 1
            val b = if (main) ui.pill(label, if (danger) Palette.alpha(Palette.RED, 60) else Palette.CYAN,
                    if (danger) Palette.RED else Palette.ON_ACCENT, if (danger) Palette.RED else null)
                else ui.pill(label, Palette.SURFACE2, Palette.TEXT)
            b.setOnClickListener { if (!keepOpen) dismiss(); action() }
            footer.addView(b, LinearLayout.LayoutParams(if (items.size == 1) MATCH_PARENT else WRAP_CONTENT, WRAP_CONTENT).apply {
                if (!main) marginEnd = px(8)
            })
        }
    }
}
