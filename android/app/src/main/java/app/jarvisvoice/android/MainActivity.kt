package app.jarvisvoice.android

import android.Manifest
import android.app.Activity
import android.app.PictureInPictureParams
import android.content.res.Configuration
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.graphics.LinearGradient
import android.graphics.Shader
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.Rational
import android.text.InputType
import android.text.TextUtils
import android.view.Gravity
import android.view.View
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.WindowInsets
import android.view.inputmethod.EditorInfo
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import app.jarvisvoice.core.Chat
import app.jarvisvoice.core.Client
import app.jarvisvoice.core.HttpError
import app.jarvisvoice.core.QuestionBook
import app.jarvisvoice.core.Session
import app.jarvisvoice.core.Settings
import app.jarvisvoice.core.Waiting
import java.util.concurrent.Executors

/** Settings are kept on the phone: the server URL, the mic, and how Jarvis behaves. */
class Prefs(ctx: Context) {
    private val p = ctx.getSharedPreferences("jarvis", Context.MODE_PRIVATE)
    var url: String
        get() = p.getString("url", "") ?: ""
        set(v) = p.edit().putString("url", v.trim()).apply()
    var headsetMic: Boolean
        get() = p.getBoolean("headsetMic", false)
        set(v) = p.edit().putBoolean("headsetMic", v).apply()
    /** After a spoken reply, listen this long for speech to start; 0 = off (v0.7). */
    var autoListenMs: Long
        get() = p.getLong("autoListenMs", 2_000)
        set(v) = p.edit().putLong("autoListenMs", v).apply()
    /** With the headset's mic, be a phone call so the end-call button hangs up (v0.7). */
    var callMode: Boolean
        get() = p.getBoolean("callMode", true)
        set(v) = p.edit().putBoolean("callMode", v).apply()
    /** Leaving the app while Jarvis runs shrinks it to a floating bubble (v0.8). */
    var bubble: Boolean
        get() = p.getBoolean("bubble", true)
        set(v) = p.edit().putBoolean("bubble", v).apply()
    /** Asked once whether Jarvis may draw over other apps (the floating bubble). */
    var askedOverlay: Boolean
        get() = p.getBoolean("askedOverlay", false)
        set(v) = p.edit().putBoolean("askedOverlay", v).apply()
    /** The Waiting screen's last answer from the PC, and when: shown while the PC is off (v0.12). */
    var waiting: String
        get() = p.getString("waiting", "") ?: ""
        set(v) = p.edit().putString("waiting", v).putLong("waitingAt", System.currentTimeMillis()).apply()
    val waitingAt: Long get() = p.getLong("waitingAt", 0)
    /** Tests only (set by tools/ui_smoke.py): place the call even with no headset, as on the emulator. */
    val callTest: Boolean get() = p.getBoolean("callTest", false)
    /** Tests only (set by tools/screenshots.py): no dead-mic check, as the emulator's mic is always silent. */
    val micWatch: Boolean get() = p.getBoolean("micWatch", true)
}

/**
 * The service reports here; the screen listens while it's open. Same process,
 * so no IPC. The conversation is kept in [history] and redrawn whenever the
 * screen opens: lines used to be delivered only to an open screen, so what
 * was said with the phone locked never appeared (25 Sep 2026).
 */
object Bus {
    private val main = Handler(Looper.getMainLooper())
    var onStatus: ((String) -> Unit)? = null
    var onLine: ((String, String) -> Unit)? = null
    var onRunning: ((Boolean) -> Unit)? = null
    var onQuestion: ((String?) -> Unit)? = null
    var onInfo: ((String) -> Unit)? = null
    var onClear: (() -> Unit)? = null
    var onWaiting: (() -> Unit)? = null
    @Volatile var isRunning = false
        private set
    @Volatile var lastStatus = "Off"
        private set
    @Volatile var question: String? = null
        private set
    @Volatile var info = ""
        private set
    @Volatile var chatTitle = ""

    fun status(t: String) { lastStatus = t; main.post { onStatus?.invoke(t); FloatingBubble.status(t) } }
    /** Whether Jarvis's screen is showing; the floating bubble shows when it isn't. */
    @Volatile var screenShowing = false
        private set
    fun screen(showing: Boolean) { screenShowing = showing; main.post { FloatingBubble.sync() } }
    private val history = ArrayList<Pair<String, String>>()
    fun history(): List<Pair<String, String>> = synchronized(history) { history.toList() }

    fun line(who: String, t: String) {
        synchronized(history) {
            history.add(who to t)
            if (history.size > 300) history.subList(0, history.size - 300).clear()
        }
        main.post { onLine?.invoke(who, t) }
    }
    /** A new or different chat: start the conversation view afresh. */
    fun clear() {
        synchronized(history) { history.clear() }
        info = ""
        main.post { onClear?.invoke() }
    }
    fun running(r: Boolean) { isRunning = r; main.post { onRunning?.invoke(r); FloatingBubble.sync() } }
    fun question(q: String?) { question = q; main.post { onQuestion?.invoke(q) } }
    /** The phone questions changed: the count on the Waiting button may have. */
    fun waiting() { main.post { onWaiting?.invoke() } }
    fun info(t: String) { info = t; main.post { onInfo?.invoke(t) } }
}

/**
 * One screen, built in code (no AndroidX, no layouts). Since v0.8 (1 Oct
 * 2026): the header and New chat / Chats / Settings; the orb (Start, then
 * Talk) with the status under it; the current chat as a card; the
 * conversation as bubbles; Yes/No while a question waits; and the text box.
 * The server URL and the headset mic moved into Settings (1 Oct).
 */
class MainActivity : Activity() {
    private lateinit var prefs: Prefs
    private lateinit var orb: Orb
    private lateinit var stopButton: Button
    private lateinit var hero: LinearLayout
    private lateinit var waitingButton: Button
    /** The Waiting screen's latest refresh; whether it's still going, failed, and what it said. */
    @Volatile private var waitingRun = 0
    private var waitingBusy = false
    @Volatile private var waitingStale = false
    private var waitingNote = ""
    private lateinit var status: TextView
    private lateinit var chatTitle: TextView
    private lateinit var chatInfo: TextView
    private lateinit var conv: LinearLayout
    private lateinit var scroll: ScrollView
    private lateinit var questionRow: LinearLayout
    private lateinit var questionText: TextView
    private lateinit var typed: EditText
    private val bg = Executors.newSingleThreadExecutor()
    private var dp = 1f
    /** Everything but the orb and the status: hidden in the floating bubble. */
    private val chrome = ArrayList<View>()
    private var inBubble = false

    private fun px(v: Int) = (v * dp).toInt()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = Prefs(this)
        dp = resources.displayMetrics.density
        val pad = px(16)
        @Suppress("DEPRECATION")
        if (Build.VERSION.SDK_INT < 35) { window.statusBarColor = Palette.BG; window.navigationBarColor = Palette.BG }
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Palette.BG)
            setPadding(pad, pad, pad, pad)
        }

        // Android 15+ draws apps edge to edge: without this the top of the
        // screen sits under the status bar. While the keyboard is up the orb
        // steps aside, so the conversation keeps its room.
        root.setOnApplyWindowInsetsListener { v, insets ->
            val bars = if (Build.VERSION.SDK_INT >= 30)
                insets.getInsets(WindowInsets.Type.systemBars() or WindowInsets.Type.ime()).let { intArrayOf(it.left, it.top, it.right, it.bottom) }
            else @Suppress("DEPRECATION") intArrayOf(insets.systemWindowInsetLeft, insets.systemWindowInsetTop, insets.systemWindowInsetRight, insets.systemWindowInsetBottom)
            if (inBubble) v.setPadding(0, 0, 0, 0)
            else v.setPadding(pad + bars[0], pad / 2 + bars[1], pad + bars[2], pad + bars[3])
            val keyboard = Build.VERSION.SDK_INT >= 30 && insets.isVisible(WindowInsets.Type.ime())
            hero.visibility = if (keyboard && !inBubble) View.GONE else View.VISIBLE
            insets
        }

        // ---- header: the name, and the three things you reach for
        val header = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        header.addView(TextView(this).apply {
            text = "Jarvis"
            textSize = 26f
            letterSpacing = 0.06f
            typeface = Typeface.create("sans-serif-medium", Typeface.BOLD)
            setTextColor(Palette.TEXT)
            paint.shader = LinearGradient(0f, 0f, 90 * dp, 0f, Palette.CYAN, Palette.VIOLET, Shader.TileMode.CLAMP)
        }, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f))
        // What needs an answer, and how the rest is getting on (28 Dec 2026).
        waitingButton = pill("Waiting", Palette.SURFACE, Palette.TEXT, Palette.LINE).apply { setOnClickListener { waiting() } }
        header.addView(waitingButton, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { marginEnd = px(8) })
        // The voice commands, one tap away (1 Oct 2026); saying "voice
        // commands" reads the same list aloud.
        header.addView(pill("Commands", Palette.alpha(Palette.VIOLET, 36), Palette.VIOLET, Palette.alpha(Palette.VIOLET, 110)).apply {
            contentDescription = "Voice commands"
            setOnClickListener { voiceCommands() }
        })
        root.addView(header, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        chrome += header

        val chips = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; setPadding(0, px(10), 0, 0) }
        for ((label, action) in listOf<Pair<String, () -> Unit>>("New chat" to { newChat() }, "Chats" to { chats() }, "Settings" to { settings() })) {
            chips.addView(pill(label, Palette.SURFACE, Palette.TEXT, Palette.LINE).apply { setOnClickListener { action() } },
                LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f).apply { marginEnd = if (label == "Settings") 0 else px(8) })
        }
        root.addView(chips, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        chrome += chips

        // ---- the orb and what Jarvis is doing
        hero = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER_HORIZONTAL }
        orb = Orb(this).apply {
            contentDescription = "Start or talk"
            setOnClickListener { if (Bus.isRunning) sendToService(JarvisService.ACTION_TALK) else start() }
        }
        hero.addView(orb, LinearLayout.LayoutParams(px(170), px(135)))
        status = TextView(this).apply { textSize = 16f; gravity = Gravity.CENTER; setTextColor(Palette.MUTED) }
        hero.addView(status, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        stopButton = pill("Stop", Palette.alpha(Palette.RED, 40), Palette.RED, Palette.alpha(Palette.RED, 120)).apply {
            contentDescription = "Stop"
            setOnClickListener { stop() }
        }
        hero.addView(stopButton, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { topMargin = px(6) })
        root.addView(hero, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))

        // ---- the chat: its title and size; tap for the list
        val card = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            background = RippleDrawable(ColorStateList.valueOf(0x22FFFFFF), rounded(Palette.SURFACE, 14f, Palette.LINE), null)
            setPadding(px(14), px(10), px(14), px(10))
            isClickable = true
            setOnClickListener { chats() }
        }
        chatTitle = TextView(this).apply {
            textSize = 15f; setTextColor(Palette.TEXT); maxLines = 1; ellipsize = TextUtils.TruncateAt.END
            typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
        }
        chatInfo = TextView(this).apply { textSize = 12f; setTextColor(Palette.MUTED); maxLines = 1; ellipsize = TextUtils.TruncateAt.END }
        card.addView(chatTitle)
        card.addView(chatInfo)
        root.addView(card, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { topMargin = px(12) })
        chrome += card

        // ---- the conversation
        conv = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(0, px(8), 0, px(8)) }
        scroll = ScrollView(this).apply { addView(conv); isVerticalFadingEdgeEnabled = true; setFadingEdgeLength(px(24)) }
        root.addView(scroll, LinearLayout.LayoutParams(MATCH_PARENT, 0, 1f))
        chrome += scroll

        // A waiting yes/no question, answerable by tapping (as on the web page).
        questionRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; visibility = View.GONE; gravity = Gravity.CENTER_VERTICAL
            background = rounded(Palette.alpha(Palette.AMBER, 28), 14f, Palette.AMBER)
            setPadding(px(12), px(8), px(8), px(8))
        }
        questionText = TextView(this).apply { textSize = 14f; setTextColor(Palette.TEXT) }
        questionRow.addView(questionText, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f))
        questionRow.addView(pill("Yes", Palette.GREEN, Palette.ON_ACCENT).apply { setOnClickListener { answer(true) } },
            LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { marginStart = px(8) })
        questionRow.addView(pill("No", Palette.alpha(Palette.RED, 50), Palette.RED, Palette.RED).apply { setOnClickListener { answer(false) } },
            LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { marginStart = px(8) })
        root.addView(questionRow, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { bottomMargin = px(8) })

        // Typing, for when the mic fails or talking isn't possible (30 Sep).
        val textRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        typed = EditText(this).apply {
            hint = "Type a message"
            contentDescription = "Message"
            setTextColor(Palette.TEXT)
            setHintTextColor(Palette.MUTED)
            textSize = 15f
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_SENTENCES or InputType.TYPE_TEXT_FLAG_MULTI_LINE
            maxLines = 4
            imeOptions = EditorInfo.IME_ACTION_SEND
            background = rounded(Palette.SURFACE2, 24f, Palette.LINE)
            setPadding(px(18), px(12), px(18), px(12))
            setOnEditorActionListener { _, id, _ -> if (id == EditorInfo.IME_ACTION_SEND) { sendTyped(); true } else false }
        }
        textRow.addView(typed, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f))
        textRow.addView(pill("Send", Palette.CYAN, Palette.ON_ACCENT).apply { setOnClickListener { sendTyped() } },
            LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { marginStart = px(8) })
        root.addView(textRow, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        chrome += textRow
        setContentView(root)
        askFrom(intent)
    }

    // A question's notification was tapped: the whole question, and a box for the answer.
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        askFrom(intent)
    }

    private fun askFrom(intent: Intent?) {
        val id = intent?.getStringExtra(PhoneQuestions.EXTRA_ID) ?: return
        intent.removeExtra(PhoneQuestions.EXTRA_ID)          // once, not again when the screen is rebuilt
        ask(id)
    }

    /** The whole question, and a box for the answer. [then] runs after it, answered or not. */
    private fun ask(id: String, then: () -> Unit = {}) {
        val question = PhoneQuestions.question(this, id) ?: return
        val sheet = Sheet(this, "Jarvis has a question")
        sheet.text(question, Palette.TEXT, 16f)
        val box = sheet.input("", "Your answer", "Answer")
        sheet.buttons("Later" to { then() }, "Send" to {
            val t = box.text.toString()
            if (t.isNotBlank()) { PhoneQuestions.reply(this, id, t); status.text = "Answer saved" }
            then()
        })
        sheet.show()
    }

    private val ui by lazy { Ui(this) }
    private fun rounded(fill: Int, radiusDp: Float, stroke: Int? = null) = ui.rounded(fill, radiusDp, stroke)
    private fun pill(label: String, fill: Int, fg: Int, stroke: Int? = null) = ui.pill(label, fill, fg, stroke)

    // Started/stopped rather than resumed/paused: in the floating bubble the
    // screen is paused but still showing, and must keep following Jarvis.
    override fun onStart() {
        super.onStart()
        Bus.screen(true)
        Bus.onStatus = { showStatus(it) }
        redraw()
        Bus.onLine = { who, t -> append(who, t) }
        Bus.onRunning = { showRunning(it) }
        Bus.onQuestion = { showQuestion(it) }
        // After each turn the title may be new (a first message, or a voice
        // command that switched chats): read it back.
        Bus.onInfo = { showChat(); refreshChat() }
        Bus.onClear = { redraw() }
        Bus.onWaiting = { showWaiting() }
        showWaiting()
        showRunning(Bus.isRunning)
        showQuestion(Bus.question)
        showChat()
        if (prefs.url.startsWith("http")) refreshChat()
        PhoneQuestions.start(this)
    }

    // Back from the system's "Display over other apps" page: the bubble may
    // have changed between the overlay and picture-in-picture.
    override fun onResume() {
        super.onResume()
        updateBubble()
    }

    /** The whole conversation again, or a hint when there's none yet. */
    private fun redraw() {
        conv.removeAllViews()
        val history = Bus.history()
        history.forEach { (who, t) -> append(who, t) }
        if (history.isEmpty()) conv.addView(TextView(this).apply {
            tag = "hint"
            text = if (prefs.url.startsWith("http"))
                "Tap Start, then say “hey Jarvis”.\nSay “voice commands” to hear what else you can say."
            else "Welcome. Tap Start to connect to your PC."
            textSize = 14f
            setTextColor(Palette.MUTED)
            gravity = Gravity.CENTER
            setPadding(px(16), px(24), px(16), px(8))
        }, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
    }

    private fun append(who: String, t: String) {
        conv.findViewWithTag<View>("hint")?.let { conv.removeView(it) }
        val (view, lp) = ui.message(who, t, (resources.displayMetrics.widthPixels * 0.8).toInt())
        conv.addView(view, lp)
        if (conv.childCount > 300) conv.removeViewAt(0)
        scroll.post { scroll.fullScroll(ScrollView.FOCUS_DOWN) }
    }

    override fun onStop() {
        Bus.screen(false)
        Bus.onStatus = null; Bus.onLine = null; Bus.onRunning = null
        Bus.onQuestion = null; Bus.onInfo = null; Bus.onClear = null; Bus.onWaiting = null
        super.onStop()
    }

    // ---- the floating bubble (v0.8, 1 Oct 2026: the web page's 🖼
    //      picture-in-picture, "so when you're on other pages on the phone you
    //      can see a little bubble of the state of Jarvis")

    private fun bubbleParams(): PictureInPictureParams {
        val b = PictureInPictureParams.Builder().setAspectRatio(Rational(1, 1))
        if (Build.VERSION.SDK_INT >= 31) b.setAutoEnterEnabled(pipBubble()).setSeamlessResizeEnabled(false)
        return b.build()
    }

    /** Picture-in-picture only as the fallback: the small overlay bubble needs "Display over other apps". */
    private fun pipBubble() = prefs.bubble && Bus.isRunning && !FloatingBubble.allowed(this)

    private fun allowOverlay() {
        startActivity(Intent(android.provider.Settings.ACTION_MANAGE_OVERLAY_PERMISSION, android.net.Uri.parse("package:$packageName")))
    }

    /** Once, on a Start: offer the small bubble (it needs a permission only the person can give). */
    private fun offerOverlay() {
        if (!prefs.bubble || prefs.askedOverlay || FloatingBubble.allowed(this)) return
        prefs.askedOverlay = true
        val sheet = Sheet(this, "Floating bubble", "See Jarvis while you use other apps")
        sheet.text("A small orb floats over other apps while Jarvis runs, showing whether it's listening, thinking or " +
            "speaking. Drag it anywhere; tap it to come back here.\n\nIt needs “Display over other apps”: " +
            "on the next screen, switch it on for Jarvis.")
        sheet.buttons("Not now" to {}, "Allow" to { allowOverlay() })
        sheet.show()
    }

    private fun updateBubble() {
        if (packageManager.hasSystemFeature(PackageManager.FEATURE_PICTURE_IN_PICTURE))
            try { setPictureInPictureParams(bubbleParams()) } catch (_: Exception) {}
    }

    override fun onUserLeaveHint() {
        super.onUserLeaveHint()
        // Android 12+ enters by itself (setAutoEnterEnabled); before that, ask.
        if (Build.VERSION.SDK_INT < 31 && pipBubble() &&
            packageManager.hasSystemFeature(PackageManager.FEATURE_PICTURE_IN_PICTURE))
            try { enterPictureInPictureMode(bubbleParams()) } catch (_: Exception) {}
    }

    override fun onPictureInPictureModeChanged(inPip: Boolean, newConfig: Configuration) {
        super.onPictureInPictureModeChanged(inPip, newConfig)
        inBubble = inPip
        for (v in chrome) v.visibility = if (inPip) View.GONE else View.VISIBLE
        if (inPip) questionRow.visibility = View.GONE else showQuestion(Bus.question)
        stopButton.visibility = if (inPip) View.GONE else if (Bus.isRunning) View.VISIBLE else View.INVISIBLE
        hero.visibility = View.VISIBLE
        hero.layoutParams = LinearLayout.LayoutParams(MATCH_PARENT, if (inPip) MATCH_PARENT else WRAP_CONTENT)
        hero.gravity = if (inPip) Gravity.CENTER else Gravity.CENTER_HORIZONTAL
        orb.layoutParams = if (inPip) LinearLayout.LayoutParams(MATCH_PARENT, 0, 1f) else LinearLayout.LayoutParams(px(170), px(135))
        orb.textSize = if (inPip) 12f else 20f
        status.textSize = if (inPip) 11f else 16f
        status.maxLines = if (inPip) 1 else Int.MAX_VALUE
        status.setPadding(0, 0, 0, if (inPip) px(4) else 0)
        if (inPip) showStatus(Bus.lastStatus)       // Jarvis's state, not a screen message
        window.decorView.requestApplyInsets()
    }

    override fun onDestroy() {
        bg.shutdownNow()
        super.onDestroy()
    }

    private fun showStatus(t: String) {
        status.text = t
        val (color, motion) = Palette.look(t, Bus.isRunning)
        status.setTextColor(if (color == Palette.MUTED) Palette.MUTED else color)
        orb.show(color, motion)
    }

    private fun showRunning(r: Boolean) {
        orb.text = if (r) "Talk" else "Start"
        stopButton.visibility = if (inBubble) View.GONE else if (r) View.VISIBLE else View.INVISIBLE
        showStatus(Bus.lastStatus)
        updateBubble()
    }

    private fun showQuestion(q: String?) {
        questionRow.visibility = if (q == null) View.GONE else View.VISIBLE
        questionText.text = q ?: ""
    }

    private fun showChat() {
        chatTitle.text = "💬  " + when (Bus.chatTitle) { "", "new" -> "New chat"; else -> Bus.chatTitle }
        chatInfo.text = Bus.info.ifBlank { "Tap for your chats" }
    }

    private fun start() {
        if (!prefs.url.startsWith("http")) { editUrl { start() }; return }
        val need = mutableListOf(Manifest.permission.RECORD_AUDIO)
        if (Build.VERSION.SDK_INT >= 33) need += Manifest.permission.POST_NOTIFICATIONS
        if (prefs.headsetMic && Build.VERSION.SDK_INT >= 31) need += Manifest.permission.BLUETOOTH_CONNECT
        val missing = need.filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
        if (missing.isNotEmpty()) { requestPermissions(missing.toTypedArray(), 1); return }
        startForegroundService(Intent(this, JarvisService::class.java))
        refreshChat()
        offerOverlay()
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) start()
        else status.text = "Jarvis needs the microphone"
    }

    private fun stop() = sendToService(JarvisService.ACTION_STOP)

    private fun sendToService(action: String, extras: Intent.() -> Unit = {}) {
        startService(Intent(this, JarvisService::class.java).setAction(action).apply(extras))
    }

    // ---- typing and tapping

    private fun sendTyped() {
        val t = typed.text.toString().trim()
        if (t.isEmpty()) return
        if (!Bus.isRunning) { status.text = "Start Jarvis first, then send"; return }
        sendToService(JarvisService.ACTION_TEXT) { putExtra(JarvisService.EXTRA_TEXT, t) }
        typed.setText("")
    }

    private fun answer(yes: Boolean) {
        if (!Bus.isRunning) return
        sendToService(JarvisService.ACTION_ANSWER) { putExtra(JarvisService.EXTRA_YES, yes) }
        showQuestion(null)
    }


    // ---- chats, settings, the session browser (v0.7): straight to the server

    private fun client(): Client? {
        val u = prefs.url
        if (!u.startsWith("http")) { status.text = "Set the server URL first (Settings)"; return null }
        return Client(u)
    }

    /** Run [work] off the main thread, then [done] on it; errors become a status line. */
    private fun <T> call(work: (Client) -> T, done: (T) -> Unit) {
        val c = client() ?: return
        bg.execute {
            val result = try { Result.success(work(c)) } catch (e: Exception) { Result.failure(e) }
            runOnUiThread {
                if (isFinishing || isDestroyed) return@runOnUiThread
                result.fold(done) { e -> status.text = explain(e) }
            }
        }
    }

    private fun explain(e: Throwable): String = when {
        e is HttpError && e.code == 404 -> "The PC's voice server is older than this app: restart voice-agent.service"
        e is HttpError -> e.message ?: "Error ${e.code}"
        e is org.json.JSONException -> "The PC's voice server is older than this app: restart voice-agent.service"
        else -> "Can't reach the PC: ${e.message}"
    }

    /** The current chat's title for the line under the buttons. */
    private fun refreshChat() {
        // With nothing on screen yet (the app just opened), show the current
        // chat's recent messages from its transcript (1 Oct: "show quite
        // a lot more text than you currently do").
        val empty = Bus.history().isEmpty()
        call({ c ->
            val chat = c.chats().firstOrNull { it.current }
            val lines = if (chat == null || !empty) emptyList()
                else c.projects().firstOrNull { it.resumable }?.let { p -> c.transcript(p.key, chat.id) }.orEmpty().takeLast(40)
            chat to lines
        }) { (chat, lines) ->
            Bus.chatTitle = chat?.title ?: "new"
            if (Bus.info.isBlank() && chat?.context != null) Bus.info(Session.tokens(chat.context) + " tokens")
            if (lines.isNotEmpty() && Bus.history().isEmpty()) {
                Bus.line("tool", "earlier in this chat")
                for (l in lines) Bus.line(if (l.who == "claude") "jarvis" else l.who, l.text)
            }
            showChat()
        }
    }

    // ---- the Waiting screen (v0.12): questions, features being built, saved notes

    private fun showWaiting() {
        val n = PhoneQuestions.unanswered(this)
        waitingButton.text = if (n == 0) "Waiting" else "Waiting $n"
        waitingButton.contentDescription = if (n == 0) "Waiting" else "Waiting: $n to answer"
        waitingButton.setTextColor(if (n == 0) Palette.TEXT else Palette.AMBER)
        waitingButton.background = ui.ripple(if (n == 0) Palette.SURFACE else Palette.alpha(Palette.AMBER, 36), 22f,
            if (n == 0) Palette.LINE else Palette.alpha(Palette.AMBER, 130))
    }

    /** Opens at once with what the phone has, then again with the PC's answer. */
    private fun waiting() {
        val sheet = Sheet(this, "Waiting")
        fillWaiting(sheet, "Updating…")
        sheet.buttons("Check inbox" to { refreshWaiting(sheet, "Checking the inbox…") { it.checkInbox() } }, keepOpen = true)
        sheet.show()
        refreshWaiting(sheet, null) { "" }
        watchWaiting(sheet)
    }

    /** While the list is open, keep it up to date: a build moves on every few minutes (v0.13). */
    private fun watchWaiting(sheet: Sheet) {
        val c = if (prefs.url.startsWith("http")) Client(prefs.url) else return
        Thread({
            while (true) {
                Thread.sleep(5_000)
                if (!sheet.dialog.isShowing || isDestroyed) return@Thread
                if (!Bus.screenShowing) continue              // the phone is locked, or another app is in front
                val run = waitingRun
                try {
                    val got = c.waiting()
                    if (got == prefs.waiting && !waitingStale) continue
                    Waiting.parse(got)
                    PhoneQuestions.exchange(applicationContext)     // what moved on may have a question
                    // Not while an inbox check is running: it says what it found, and brings its own list.
                    runOnUiThread {
                        if (sheet.dialog.isShowing && run == waitingRun && !waitingBusy) {
                            prefs.waiting = got
                            if (waitingStale) waitingNote = ""
                            waitingStale = false
                            fillWaiting(sheet, waitingNote)
                        }
                    }
                } catch (_: Exception) { }                    // the PC went off: the list stays as it was
            }
        }, "jarvis-waiting-watch").start()
    }

    /** The inbox's switch (v0.14). Switching it on checks at once, for what was saved while it was off. */
    private fun switchInbox(sheet: Sheet, on: Boolean) =
        refreshWaiting(sheet, null, lost = "The PC can't be reached, so the inbox wasn't changed. Try again when it's back.",
            then = { if (on) refreshWaiting(sheet, "Checking the inbox…") { it.checkInbox() } }) { it.pauseInbox(!on); "" }

    /** [lost] is what to say if the PC can't be reached; [then] runs if all went well. */
    private fun refreshWaiting(sheet: Sheet, busy: String?, lost: String? = null, then: () -> Unit = {}, first: (Client) -> String) {
        val c = client() ?: return fillWaiting(sheet, "Set the server URL first (Settings)")
        if (busy != null) fillWaiting(sheet, busy)
        val run = ++waitingRun
        waitingBusy = true
        // Its own thread: an inbox check can take a minute, and Chats and the rest share [bg].
        Thread({
            var stale = false
            var ok = false
            val note = try {
                val said = first(c)
                val got = c.waiting()
                Waiting.parse(got)                    // only keep what can be read back
                prefs.waiting = got
                PhoneQuestions.exchange(applicationContext)
                ok = true
                said
            } catch (e: HttpError) { explain(e) } catch (e: org.json.JSONException) { explain(e) } catch (_: Exception) {
                stale = true
                lost ?: "The PC can't be reached, so this may be out of date" +
                    (if (prefs.waitingAt > 0) " (from ${clock(prefs.waitingAt)})" else "") +
                    ". You can still answer: it's sent when the PC is back."
            }
            // Only the latest has the say: opening the list mustn't wipe out "Checking the inbox…".
            runOnUiThread {
                if (run == waitingRun) {
                    waitingBusy = false; waitingStale = stale; waitingNote = note
                    if (sheet.dialog.isShowing) fillWaiting(sheet, note)
                    if (ok) then()
                }
            }
        }, "jarvis-waiting").start()
    }

    private fun clock(t: Long) = java.text.SimpleDateFormat("EEE d MMM HH:mm", java.util.Locale.getDefault()).format(t)

    private fun fillWaiting(sheet: Sheet, note: String) {
        sheet.body.removeAllViews()
        if (note.isNotBlank()) sheet.text(note, size = 13f)
        val w = try { Waiting.parse(prefs.waiting) } catch (_: org.json.JSONException) { null }
        // At the top, because a paused inbox is easy to forget.
        w?.inbox?.let { box ->
            sheet.switchRow("Inbox", box.label, on = !box.paused, icon = if (box.paused) "Ⅱ" else "✓",
                accent = if (box.paused) Palette.AMBER else Palette.GREEN) { on -> switchInbox(sheet, on) }
        }
        val now = System.currentTimeMillis()
        val (due, later) = PhoneQuestions.all(this).partition { it.answered || it.askAt <= now }
        sheet.section("Questions for you")
        if (due.isEmpty()) sheet.text("Nothing needs an answer.")
        for (q in due) {
            if (q.answered) sheet.row(q.question, "You said “${q.reply}”. " + (q.note ?: if (q.stage == QuestionBook.Stage.SENT)
                "The PC is dealing with it" else "Goes to the PC when it can be reached"), icon = "✓", accent = Palette.GREEN)
            else sheet.row(q.question, "Tap to answer", icon = "?", accent = Palette.AMBER) { ask(q.id) { waiting() } }
        }
        for (q in later) sheet.row(q.question, "Comes up ${clock(q.askAt)}", icon = "◷", accent = Palette.VIOLET) { ask(q.id) { waiting() } }

        if (w == null) return
        w.trouble?.let { sheet.text("Some of this is missing: $it", Palette.RED, 13f) }
        sheet.section("Features")
        if (w.features.isEmpty()) sheet.text("None in the queue.")
        for (f in w.features) {
            val (icon, colour) = look(f.state)
            val open = f.link?.let { link -> { openLink(link) } }
            sheet.row(f.title, f.project + " · " + f.label + (if (open != null) ". Tap to open it" else ""), icon = icon,
                accent = colour, step = f.step, steps = f.steps, onClick = open)
        }
        sheet.section("Notes saved from chats")
        if (w.notes.isEmpty()) sheet.text("None.")
        for (n in w.notes) { val (icon, colour) = look(n.state); sheet.row(n.title, n.label, icon = icon, accent = colour) }
    }

    /** An icon and a colour for a stage; one this version doesn't know looks like something just sitting there. */
    private fun look(state: String): Pair<String, Int> = when (state) {
        "ready", "asked", "new", "stuck" -> "!" to Palette.AMBER
        "building", "queued", "going-live", "undoing", "sent" -> "⚙" to Palette.CYAN
        "live", "done" -> "✓" to Palette.GREEN
        "failed" -> "✕" to Palette.RED
        else -> "•" to Palette.VIOLET
    }

    private fun openLink(link: String) {
        try { startActivity(Intent(Intent.ACTION_VIEW, android.net.Uri.parse(link))) }
        catch (_: android.content.ActivityNotFoundException) { status.text = "No browser to open $link" }
    }

    private fun newChat() {
        call({ c -> c.newChat() }) {
            Bus.clear()
            Bus.chatTitle = "new"
            Bus.line("tool", "new chat: the last one is kept under Chats")
            showChat()
        }
    }

    private fun openChat(id: String) {
        call({ c -> c.openChat(id) }) { (title, lines) ->
            Bus.clear()
            Bus.chatTitle = title
            Bus.line("tool", "continuing “$title”")
            for (l in lines) Bus.line(if (l.who == "claude") "jarvis" else l.who, l.text)
            refreshChat()
        }
    }

    // ---- the sheets (v0.8, 1 Oct 2026): Chats, Settings, Commands and the
    //      rest slide up in the app's own look, not stock pop-up menus

    /** The server URL (in Settings since v0.8; asked for on the first Start). */
    private fun editUrl(then: (() -> Unit)? = null) {
        val sheet = Sheet(this, "Server URL", "Your PC's Jarvis address")
        val box = sheet.input(prefs.url, "https://my-pc.tailnet.ts.net/voice", "Server URL", uri = true)
        sheet.text("For example https://my-pc.my-tailnet.ts.net/voice" +
            if (Bus.isRunning) ". A change takes effect from the next Start." else ".", size = 13f)
        sheet.buttons("Cancel" to {}, "Save" to {
            val u = box.text.toString().trim()
            if (!u.startsWith("http")) status.text = "The URL starts with https://"
            else {
                prefs.url = u
                PhoneQuestions.start(this)
                redraw()
                then?.invoke() ?: refreshChat()
            }
        })
        sheet.show()
    }

    /** "Today 14:03", "Yesterday 09:10" or "30 Sep 14:03", from an ISO time or epoch seconds. */
    private fun whenText(last: String): String {
        val ms = when {
            last.contains('T') -> try {
                java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm", java.util.Locale.UK).parse(last.take(16))?.time
            } catch (_: Exception) { null }
            else -> last.toDoubleOrNull()?.let { (it * 1000).toLong() }
        } ?: return last
        val day = java.text.SimpleDateFormat("yyyyMMdd", java.util.Locale.UK)
        val now = System.currentTimeMillis()
        val time = java.text.SimpleDateFormat("HH:mm", java.util.Locale.UK).format(java.util.Date(ms))
        return when (day.format(java.util.Date(ms))) {
            day.format(java.util.Date(now)) -> "Today $time"
            day.format(java.util.Date(now - 86_400_000)) -> "Yesterday $time"
            else -> java.text.SimpleDateFormat("d MMM HH:mm", java.util.Locale.UK).format(java.util.Date(ms))
        }
    }

    private fun meta(c: Chat): String {
        val bits = ArrayList<String>()
        if (c.last.isNotBlank()) bits += whenText(c.last)
        if (c.turns > 0) bits += "${c.turns} message" + if (c.turns == 1) "" else "s"
        c.context?.let { bits += Session.tokens(it) + " tokens" }
        return bits.joinToString(" · ")
    }

    private fun chats() {
        call({ c -> c.chats() }) { chats ->
            val current = chats.firstOrNull { it.current }
            val sheet = Sheet(this, "Chats", current?.let { "Now: " + it.title } ?: "Nothing said in this chat yet")
            val none = { status.text = "No chat yet: say something first" }
            sheet.tiles(
                Triple("＋", "New", { newChat() }),
                Triple("✎", "Rename", { current?.let { rename(it) } ?: none() }),
                Triple("⇣", "Compact", { current?.let { compact(it) } ?: none() }),
                Triple("▤", "Browse", { browse() }))
            sheet.section("Your voice chats")
            if (chats.isEmpty()) sheet.text("No chats yet. Say “hey Jarvis” to start one.")
            for (c in chats) {
                sheet.row(c.title, meta(c), icon = if (c.current) "●" else "💬",
                    accent = if (c.current) Palette.CYAN else Palette.VIOLET, selected = c.current, chevron = !c.current,
                    onClick = if (c.current) null else ({ openChat(c.id) }))
            }
            sheet.show()
        }
    }

    private fun rename(chat: Chat) {
        val sheet = Sheet(this, "Rename this chat", "The name shown under Chats")
        val box = sheet.input(chat.title, "A short name", "Chat name")
        box.setSelectAllOnFocus(true)
        sheet.buttons("Cancel" to {}, "Save" to {
            val name = box.text.toString().trim()
            call({ c -> c.renameChat(chat.id, name) }) { Bus.chatTitle = name.ifEmpty { chat.title }; showChat() }
        })
        sheet.show()
    }

    /**
     * Claude Code's /compact: every message re-reads the whole chat (the voice
     * chat of 23-30 Sep: 430k tokens, about 27¢ a message), so a summary makes
     * each later one cheaper and quicker. The full history stays readable.
     */
    private fun compact(chat: Chat) {
        val sheet = Sheet(this, "Compact this chat?", chat.title)
        chat.context?.let { sheet.stats(Session.tokens(it) to "tokens re-read on every message", accent = Palette.AMBER) }
        sheet.text("Claude summarises the conversation so far, so each later message is cheaper and quicker. " +
            "The full history stays readable under Chats. You can also say “compact this chat”.")
        sheet.buttons("Cancel" to {}, "Compact" to {
            status.text = "Compacting… (can take a minute)"
            call({ c -> c.compact() }) { r ->
                val before = if (r.isNull("before")) null else r.optLong("before")
                val msg = if (r.optBoolean("compacted")) "compacted" + (before?.let { ": was ${Session.tokens(it)} tokens" } ?: "")
                    else "not compacted: " + r.optString("result")
                status.text = msg.replaceFirstChar { it.uppercase() }
                Bus.line("tool", msg)
                Bus.info("compacted")
            }
        })
        sheet.show()
    }

    /** Every project's sessions, read-only; the working folder's can be continued. */
    private fun browse() {
        call({ c -> c.projects() }) { projects ->
            val sheet = Sheet(this, "All sessions", "Every Claude Code session on the PC, by folder", back = { chats() })
            for (p in projects) {
                sheet.row(p.label, "${p.sessions} session" + (if (p.sessions == 1) "" else "s") +
                        if (p.resumable) " · can continue" else " · read-only",
                    icon = "▤", accent = if (p.resumable) Palette.CYAN else Palette.VIOLET) { sessions(p) }
            }
            if (projects.isEmpty()) sheet.text("No sessions found.")
            sheet.show()
        }
    }

    private fun sessions(p: app.jarvisvoice.core.Project) {
        call({ c -> c.sessions(p.key) }) { sessions ->
            val sheet = Sheet(this, p.label, if (p.resumable) "Tap one to read it, then continue it by voice" else "Read-only", back = { browse() })
            for (s in sessions) sheet.row(s.title, meta(s), icon = if (s.current) "●" else "💬",
                accent = if (s.current) Palette.CYAN else Palette.VIOLET, selected = s.current) { showTranscript(p, s) }
            if (sessions.isEmpty()) sheet.text("No sessions in this folder.")
            sheet.show()
        }
    }

    private fun showTranscript(p: app.jarvisvoice.core.Project, chat: Chat) {
        call({ c -> c.transcript(p.key, chat.id) }) { lines ->
            val sheet = Sheet(this, chat.title, meta(chat), back = { sessions(p) })
            if (lines.isEmpty()) sheet.text("Nothing said in this session.")
            sheet.conversation(lines.map { (if (it.who == "claude") "jarvis" else it.who) to it.text.take(6000) })
            if (p.resumable && !chat.current) sheet.buttons("Continue this chat" to { openChat(chat.id) })
            sheet.show().toEnd()
        }
    }

    private val listenChoices = listOf(0L to "Off", 1_000L to "1 second", 2_000L to "2 seconds", 3_000L to "3 seconds", 5_000L to "5 seconds")

    private fun settings() {
        if (!prefs.url.startsWith("http")) { showSettings(null); return }
        val c = Client(prefs.url)
        bg.execute {
            val s = try { c.settings() } catch (e: Exception) { null }
            runOnUiThread { if (!isFinishing && !isDestroyed) showSettings(s) }
        }
    }

    private fun showSettings(s: Settings?) {
        val sheet = Sheet(this, "Settings", "Jarvis v" + JarvisService.VERSION)
        val later = if (Bus.isRunning) " (from the next Start)" else ""
        val pc = if (prefs.url.startsWith("http")) "PC unreachable" else "set the URL first"

        /** An on/off row that flips in place. */
        fun toggle(title: String, subtitle: String, icon: String, get: () -> Boolean, set: (Boolean) -> Unit) {
            var card: LinearLayout? = null
            card = sheet.row(title, subtitle, icon = icon, value = if (get()) "On" else "Off", keepOpen = true) {
                set(!get())
                (card?.getChildAt(card!!.childCount - 1) as? TextView)?.text = if (get()) "On" else "Off"
                status.text = "$title: " + (if (get()) "on" else "off") + later
            }
        }

        sheet.section("Connection")
        sheet.row("Server URL", prefs.url.removePrefix("https://").removePrefix("http://").ifBlank { "not set" }, icon = "⌂") { editUrl() }
        toggle("Headset mic", "Use the headphones' mic; replies at call quality", "🎧", { prefs.headsetMic }, { prefs.headsetMic = it })
        toggle("End-call button hangs up", "Jarvis runs as a phone call", "☎", { prefs.callMode }, { prefs.callMode = it })

        sheet.section("Claude")
        sheet.row("Model", if (s == null) pc else null, icon = "✦", accent = Palette.VIOLET, value = s?.modelLabel()) {
            s?.let { pick("Model", it.models.map { m -> m.id to (if (m.id.isEmpty()) byDefault(it.defaultModel) else m.label) }, it.model) { id -> setModel(model = id) } }
        }
        sheet.row("Effort", if (s == null) pc else null, icon = "◔", accent = Palette.VIOLET, value = s?.effortLabel()) {
            s?.let { pick("Effort", it.efforts.map { e -> e.id to (if (e.id.isEmpty()) byDefault(it.defaultEffort) else e.label) }, it.effort) { id -> setModel(effort = id) } }
        }
        if (s == null || s.approvals.isNotEmpty()) {
            sheet.row("Approvals", if (s == null) pc else s.approvals.firstOrNull { it.id == s.approval }?.detail,
                icon = "✓", accent = Palette.VIOLET, value = s?.approvalLabel()) {
                s?.let { pickApproval(it) }
            }
        }

        sheet.section("Listening")
        sheet.row("Listen after a reply", "Opens the mic so you can answer straight away", icon = "◉",
            value = listenChoices.firstOrNull { it.first == prefs.autoListenMs }?.second ?: "${prefs.autoListenMs} ms") {
            pick("Listen after a reply", listenChoices.map { it.first.toString() to it.second }, prefs.autoListenMs.toString()) { v ->
                prefs.autoListenMs = v.toLong()
                if (Bus.isRunning) sendToService(JarvisService.ACTION_SETTINGS)
                status.text = "Listen after a reply: " + (listenChoices.firstOrNull { it.first == v.toLong() }?.second ?: v)
            }
        }
        toggle("Floating bubble", if (FloatingBubble.allowed(this)) "A small orb over other apps while Jarvis runs"
                else "Needs “Display over other apps”: turn on to allow", "◎", { prefs.bubble }) {
            prefs.bubble = it
            updateBubble()
            if (it && !FloatingBubble.allowed(this)) allowOverlay()
        }

        sheet.section("More")
        sheet.row("Voice commands", "What you can say, and what it does", icon = "“", accent = Palette.VIOLET) { voiceCommands() }
        sheet.row("Usage", "Cost today, this week and this chat", icon = "$", accent = Palette.GREEN) { usage() }

        sheet.section("Questions")
        val free = getSystemService(android.os.PowerManager::class.java).isIgnoringBatteryOptimizations(packageName)
        sheet.row("Battery use", if (free) "Questions are fetched about every 15 minutes"
            else "Set to Unrestricted, and turn off “Pause app activity if unused”, so questions arrive on time",
            icon = "?", accent = Palette.AMBER, value = if (free) "Unrestricted" else "Limited") {
            startActivity(Intent(android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS, android.net.Uri.parse("package:$packageName")))
        }
        sheet.show()
    }

    /**
     * What Jarvis does itself when a message is only one of these phrases
     * (the server's voice_command, v0.8). Saying "voice commands" reads the
     * same list aloud, for when the phone is in a pocket.
     */
    private fun voiceCommands() {
        val sheet = Sheet(this, "Voice commands", "Say one on its own; anything longer goes to Claude")
        val groups = listOf(
            "Chats" to listOf(
                "“New chat”" to "Starts a fresh chat; the last one is kept",
                "“Compact this chat”" to "Summarises it, so each message costs less",
                "“List my chats”" to "Reads out your latest five",
                "“Switch to the holiday chat”" to "Any word from the chat's name",
                "“Go back to the last chat”" to "The one before this"),
            "Claude" to listOf(
                "“Use Sonnet”" to "Or Opus, Fable, Haiku, the default model",
                "“Set effort to high”" to "Or low, medium, max",
                "“Set approvals to three”" to "1 asks before everything, 4 asks nothing",
                "“Ask for everything”, “Ask nothing”" to "Levels 1 and 4 by name"),
            "Checking" to listOf(
                "“How much have I used?”" to "Today, this week, this chat",
                "“Which chat is this?”" to "Its name, size and model"),
            "Anytime" to listOf(
                "“Yes” / “No”" to "Answers Jarvis's questions",
                "“Voice commands”" to "Reads this list aloud"))
        for ((group, items) in groups) {
            sheet.section(group)
            for ((say, does) in items) sheet.row(say, does, icon = "“", accent = if (group == "Claude") Palette.VIOLET else Palette.CYAN, chevron = false)
        }
        sheet.text("\nThe hang-up button on your headphones ends Jarvis.", size = 13f)
        sheet.show()
    }

    /** "Default (opus[1m])": what the desk's own settings mean by default. */
    private fun byDefault(what: String) = "Default" + if (what.isNotEmpty()) " ($what)" else ""

    private fun pick(title: String, options: List<Pair<String, String>>, current: String, chosen: (String) -> Unit) {
        val sheet = Sheet(this, title, back = { settings() })
        for ((id, label) in options) sheet.row(label, selected = id == current, chevron = false) { chosen(id) }
        sheet.show()
    }

    /** The four approval levels, each with what it means underneath. */
    private fun pickApproval(s: Settings) {
        val sheet = Sheet(this, "Approvals", "What Jarvis asks before doing", back = { settings() })
        for (a in s.approvals) sheet.row("${a.id}: ${a.label}", a.detail, selected = a.id == s.approval, chevron = false) {
            call({ c -> c.setSettings(approval = a.id) }) { now ->
                status.text = "Approvals: ${now.approvalLabel()}"
                Bus.line("tool", "from the next message: approvals ${now.approvalLabel()}")
            }
        }
        sheet.show()
    }

    private fun setModel(model: String? = null, effort: String? = null) {
        call({ c -> c.setSettings(model, effort) }) { s ->
            status.text = "Model: ${s.modelLabel()} · effort: ${s.effortLabel()}"
            Bus.line("tool", "from the next message: model ${s.modelLabel()}, effort ${s.effortLabel()}")
        }
    }

    private fun usage() {
        call({ c -> c.usage() }) { u ->
            val sheet = Sheet(this, "Usage", "At API list prices, as Claude Code reports them", back = { settings() })
            fun money(key: String) = u.optJSONObject(key)?.let { o ->
                if (o.optInt("turns") > o.optInt("unpriced", 0)) Session.money(o.optDouble("cost", 0.0)) else "—"
            } ?: "—"
            fun turns(key: String) = u.optJSONObject(key)?.optInt("turns") ?: 0
            sheet.stats(money("today") to "today · ${turns("today")} msgs", money("week") to "7 days · ${turns("week")} msgs", accent = Palette.GREEN)
            val chat = u.optJSONObject("chat")
            val size = chat?.takeUnless { it.isNull("context") }?.let { Session.tokens(it.optLong("context")) }
            val total = chat?.takeUnless { it.isNull("total") }?.let { Session.money(it.optDouble("total")) }
            if (size != null || total != null) sheet.stats(*listOfNotNull(
                size?.let { it to "tokens in this chat" }, (total ?: money("chat")).let { it to "this chat in all" }).toTypedArray(),
                accent = Palette.CYAN)
            val unpriced = listOf("today", "week").sumOf { u.optJSONObject(it)?.optInt("unpriced", 0) ?: 0 }
            sheet.text(u.optString("note") + if (unpriced > 0) " $unpriced older messages weren't priced." else "", size = 12.5f)
            sheet.buttons("Plan limits" to {
                status.text = "Asking Claude Code for the plan limits…"
                call({ c -> c.planUsage() }) { text ->
                    status.text = "Plan limits"
                    val limits = Sheet(this, "Plan limits", "Claude Code's /usage", back = { usage() })
                    limits.text(text.ifBlank { "(nothing came back)" }, color = Palette.TEXT, size = 14f)
                    limits.show()
                }
            })
            sheet.show()
        }
    }
}
