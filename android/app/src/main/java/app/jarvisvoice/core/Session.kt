package app.jarvisvoice.core

import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

/** LISTEN high = listening; SENT lower = sent (and mic closed); FAIL = buzz; QUESTION = long tone;
 *  ONLINE = two quick beeps, the PC is reachable again. */
enum class Beep { LISTEN, SENT, FAIL, QUESTION, ONLINE }

/** What the session needs from the device. The Android service implements it; tests fake it. */
interface Io {
    fun beep(kind: Beep)
    fun play(wav: ByteArray)          // queue a reply chunk; chunks play in order
    fun silence()                     // stop anything playing, drop the queue
    fun status(text: String)          // one line: notification, screen
    fun line(who: String, text: String) {}   // the conversation: "you", "jarvis", "tool", "error"
    /** True while reply audio is queued or playing. Auto-listen waits for it. */
    fun playing(): Boolean = false
    /** A yes/no question is waiting ([question]) or was answered (null): the screen shows Yes/No buttons. */
    fun question(question: String?) {}
    /** One line about the chat after each turn, e.g. "430k tokens · this reply 27¢". */
    fun info(text: String) {}
}

/**
 * The hands-free loop: listen for "Hey Jarvis", record the message, send it,
 * play the reply. The same behaviour as the web page's wake-word mode, which
 * was tested on the phone on 24 Sep 2026 -- this exists because Android
 * silences a web page's mic 10-20s after the screen locks, and only an app
 * with a microphone foreground service may listen with the screen off.
 *
 * Threads: [onFrame] is called from ONE thread (the mic loop) for every frame,
 * and all recording state lives on it. Network calls run on executors and
 * hand results back through atomics and volatiles.
 *
 * A yes/no question from the server (Claude wants to run a command) is
 * "pending" until answered; while it is, the next message is recorded as the
 * answer, the status says so, and a double beep repeats every [reminderMs].
 * On 24 Sep a question waited ~50s unnoticed and the next message was taken as
 * its answer; the reminder is the fix on this side, and the server now treats
 * words that are neither yes nor no as a message rather than a refusal.
 *
 * Auto-listen (v0.7, 30 Sep 2026): starting a reply after
 * Jarvis speaks meant saying "Hey Jarvis" again, which felt clunky. So when a
 * spoken reply has finished playing -- or a yes/no question has been asked --
 * the mic opens by itself, with the usual listening beep. If no speech starts
 * within [autoListenMs] it closes again and sends nothing, with the "sent"
 * tone, the preferred mic-closed sound (not the error buzz). 0 = off.
 * Not after a typed message: typing means he can't talk just now.
 *
 * Can't reach the PC (v0.7): wake-word detection runs on the PC, so when the
 * phone loses its connection "Hey Jarvis" silently stops working (30 Sep
 * 2026, 13:59: ten-second connect timeouts to the tailnet, and the user "not sure
 * why"). Now the first failure buzzes and says so, audio stops being sent,
 * the PC is checked every few seconds, and a beep says when it's back. Chunks
 * that waited out the outage in the queue are dropped rather than scored late.
 */
class Session(
    private val client: Client,
    private val io: Io,
    private val clock: () -> Long = System::currentTimeMillis,
    private val reminderMs: Long = 20_000,
    private val cooldownMs: Long = 2_000,
    private val maxInflight: Int = 4,
    private val speech: SpeechDetector? = null,   // null: the loudness rule decides (see Endpointer)
    autoListenMs: Long = 0,
    private val probeMs: Long = 3_000,
    private val staleMs: Long = 4_000,
) {
    private val gate = WakeGate()
    private val wakeExec: ExecutorService = Executors.newSingleThreadExecutor()
    private val turnExec: ExecutorService = Executors.newSingleThreadExecutor()
    private val answerExec: ExecutorService = Executors.newSingleThreadExecutor()
    // Diagnostics go to the server's journal on their own thread: a slow
    // network must never stall the mic loop.
    private val logExec: ExecutorService = Executors.newSingleThreadExecutor()

    private val inflight = AtomicInteger(0)
    private val wakeRequested = AtomicBoolean(false)
    @Volatile private var lastScore = 0.0
    @Volatile var busy = false
        private set
    @Volatile var pending: String? = null
        private set
    @Volatile private var pendingQuestion = ""
    @Volatile private var nextReminder = 0L
    @Volatile private var cooldownUntil = 0L
    @Volatile var closed = false
        private set

    /** How long auto-listen waits for speech to start (ms); 0 = off. Can change while running. */
    @Volatile var autoListenMs: Long = autoListenMs

    // Auto-listen is armed when a reply finishes or a question has been
    // spoken, and fires on the mic thread once the audio has played out.
    @Volatile private var autoArmed = false
    /** Auto-listen will open the mic once the reply has played out (for tests and diagnostics). */
    val autoListenArmed: Boolean get() = autoArmed
    @Volatile private var autoFor: String? = null      // the question id it's armed for, if any
    @Volatile private var lastSay = ""

    // The connection to the PC, as the wake-word stream sees it.
    @Volatile var offline = false
        private set
    @Volatile private var offlineSince = 0L
    @Volatile private var nextProbe = 0L
    private val probing = AtomicBoolean(false)

    private class Recording(val forAnswer: String?, val end: Endpointer, val auto: Boolean) {
        val frames = ArrayList<ShortArray>()
    }
    private var recording: Recording? = null

    // diagnostics, the same shape as the page's wake-beat
    private var beatMs = 0.0
    private var beatMax = 0.0
    private var beatSent = 0

    /** Warm the PC's detector up before streaming (it takes ~2.5s to load the model). */
    fun start() {
        log("app-start", mapOf("autoListenMs" to autoListenMs))
        wakeExec.submit {
            try { client.wake(ShortArray(0), reset = true) } catch (e: Exception) { log("wake-warm-fail", mapOf("msg" to e.toString())) }
        }
        io.status(IDLE)
    }

    fun close() {
        closed = true
        autoArmed = false
        wakeExec.shutdownNow(); answerExec.shutdownNow()
        if (busy) Thread { try { client.stop() } catch (_: Exception) {} }.start()
        turnExec.shutdownNow()
        io.silence()
        log("app-stop")
        logExec.shutdown()
    }

    /** One frame from the mic (16 kHz mono PCM16, ~100 ms). Mic thread only. */
    fun onFrame(frame: ShortArray, n: Int = frame.size) {
        if (closed) return
        val f = if (n == frame.size) frame else frame.copyOf(n)
        val level = rms(f)
        beat(level, msOf(n))
        if (wakeRequested.getAndSet(false)) startRecording()
        else if (autoArmed && recording == null && !io.playing()) {
            val forQ = autoFor
            // For a reply: once the turn is over. For a question: while it's
            // still waiting (it may have been answered by a tap meanwhile).
            val ready = if (forQ == null) !busy else forQ == pending
            if (ready || forQ != null) autoArmed = false
            if (ready && autoListenMs > 0 && !offline) startRecording(auto = true)
        }

        val r = recording
        if (r != null) {
            r.frames.add(f)
            if (r.end.feed(level, msOf(n), isSpeech(f))) finishRecording(r)
            return
        }
        val now = clock()
        if (pending != null && now >= nextReminder) {
            nextReminder = now + reminderMs
            io.beep(Beep.QUESTION)
            log("question-reminder")
        }
        if (offline) {
            gate.feed(f, level)                       // keep the noise floor current, send nothing
            gate.clear()
            if (now >= nextProbe) probe()
            return
        }
        if (now < cooldownUntil) return
        for (chunk in gate.feed(f, level)) sendWake(chunk)
    }

    private var speechFailed = false

    /** The detector's verdict, or null (loudness rule) if there is none or it fails. */
    private fun isSpeech(f: ShortArray): Boolean? {
        val d = speech ?: return null
        if (speechFailed) return null
        return try { d.isSpeech(f) } catch (e: Exception) {
            speechFailed = true
            log("vad-fail", mapOf("msg" to e.toString()))
            null
        }
    }

    /** Treat this like "Hey Jarvis" (a button in the app, or the headset button). */
    fun talk() { autoArmed = false; wakeRequested.set(true) }

    /**
     * A typed message (the app's text box). With a question waiting it's the
     * answer, judged like spoken words; otherwise it's a turn of its own.
     */
    fun sendText(text: String) {
        val t = text.trim()
        if (t.isEmpty() || closed) return
        val id = pending
        if (id != null) {
            io.line("you", t)
            answerAsync(id, text = t)
            return
        }
        if (busy) {
            io.line("error", "Still working on the last message: Stop it first, or wait.")
            return
        }
        autoArmed = false
        io.silence()
        log("typed", mapOf("chars" to t.length))
        busy = true                                    // before the executor picks it up, so a second tap can't slip in
        turnExec.submit { runTurn(null, t) }
    }

    /** The Yes / No buttons for the waiting question. */
    fun answer(yes: Boolean) {
        val id = pending ?: return
        io.line("you", if (yes) "Yes" else "No")
        answerAsync(id, decision = if (yes) "yes" else "no")
    }

    private fun answerAsync(id: String, text: String? = null, decision: String? = null) {
        autoArmed = false
        io.status("Checking your answer…")
        try {
            answerExec.submit {
                try {
                    val res = client.answerText(id, text, decision)
                    log("answer", mapOf("verdict" to res.optString("verdict"), "how" to if (decision != null) "button" else "typed"))
                } catch (e: Exception) {
                    io.line("error", e.message ?: e.toString())
                    log("answer-fail", mapOf("msg" to e.toString()))
                }
            }
        } catch (_: java.util.concurrent.RejectedExecutionException) {}
    }

    private fun sendWake(chunk: WakeChunk) {
        if (inflight.get() >= maxInflight) {          // slow network: drop, don't queue up a backlog
            gate.markReset()
            log("wake-drop")
            return
        }
        inflight.incrementAndGet()
        beatSent++
        val queuedAt = clock()
        try {
            wakeExec.submit {
                try {
                    if (offline || clock() - queuedAt > staleMs) {
                        // Waited out a slow or dead connection: "Hey Jarvis" said
                        // 10s ago mustn't start a recording now.
                        gate.markReset()
                        return@submit
                    }
                    val res = client.wake(chunk.pcm, chunk.reset)
                    reachable()
                    if (res.hit && !closed) {
                        lastScore = res.score
                        cooldownUntil = clock() + cooldownMs
                        wakeRequested.set(true)
                        log("wake", mapOf("score" to res.score, "busy" to busy, "pending" to (pending != null)))
                    }
                } catch (e: java.io.IOException) {
                    unreachable(e)                    // no connection (an HttpError isn't an IOException)
                } catch (e: Exception) {
                    log("wake-fail", mapOf("msg" to e.toString()))
                } finally {
                    inflight.decrementAndGet()
                }
            }
        } catch (_: java.util.concurrent.RejectedExecutionException) {
            inflight.decrementAndGet()
        }
    }

    /** A network failure (not an HTTP error): say so, once, and start checking for the PC. */
    private fun unreachable(e: Exception) {
        if (closed) return
        if (!offline) {
            offline = true
            offlineSince = clock()
            nextProbe = clock() + probeMs
            io.beep(Beep.FAIL)
            io.status(OFFLINE)
            io.line("error", "Can't reach the PC, so \"hey Jarvis\" won't work. I'll beep when it's back.")
            log("offline", mapOf("msg" to e.toString()))
        }
    }

    private fun reachable() {
        if (!offline || closed) return
        offline = false
        gate.markReset()
        io.beep(Beep.ONLINE)
        io.status(if (pending != null) QUESTION_WAITING else IDLE)
        val s = (clock() - offlineSince) / 1000
        io.line("tool", "connected to the PC again (${s}s without it)")
        log("online", mapOf("downS" to s))
    }

    /** While offline: is the PC back? One check at a time, off the mic thread. */
    private fun probe() {
        nextProbe = clock() + probeMs
        if (!probing.compareAndSet(false, true)) return
        Thread({
            try {
                client.state(connectTimeout = 4_000)
                reachable()
            } catch (_: Exception) {
            } finally {
                probing.set(false)
            }
        }, "jarvis-probe").apply { isDaemon = true; start() }
    }

    private fun startRecording(auto: Boolean = false) {
        if (recording != null) return
        autoArmed = false
        gate.clear()
        io.silence()                                  // talking over a reply cuts it off
        val forAnswer = pending
        if (busy && forAnswer == null) {              // "Hey Jarvis" while it works = interrupt
            io.line("tool", "interrupted")
            log("interrupt")
            answerExec.submit { try { client.stop() } catch (_: Exception) {} }
        }
        try { speech?.reset() } catch (_: Exception) {}
        val end = if (auto) Endpointer(seedFloor = gate.floor, noSpeechMs = autoListenMs.toDouble())
            else Endpointer(seedFloor = gate.floor)
        recording = Recording(forAnswer, end, auto)
        io.beep(Beep.LISTEN)
        io.status(if (forAnswer != null) "Answer: yes or no?" else if (auto) "Listening… just talk" else "Listening…")
        log(if (auto) "auto-listen" else "listening", mapOf("forAnswer" to (forAnswer != null)))
    }

    private fun finishRecording(r: Recording) {
        recording = null
        cooldownUntil = clock() + 500
        log("auto-end", mapOf("heard" to r.end.heard, "vad" to (speech != null && !speechFailed), "auto" to r.auto))
        if (!r.end.heard) {
            if (r.auto) {
                // Nothing said: close quietly, with the preferred "mic closed" tone.
                io.beep(Beep.SENT)
                io.status(if (pending != null) QUESTION_WAITING else IDLE)
                log("auto-listen-closed")
                return
            }
            io.line("tool", "didn't hear anything")
            io.beep(Beep.FAIL)
            io.status(if (pending != null) QUESTION_WAITING else "Didn't hear anything")
            return
        }
        val n = r.frames.sumOf { it.size }
        val pcm = ShortArray(n)
        var o = 0
        for (fr in r.frames) { fr.copyInto(pcm, o); o += fr.size }
        val body = wav(pcm)
        io.beep(Beep.SENT)
        val id = r.forAnswer
        if (id != null) {
            io.status("Checking your answer…")
            answerExec.submit {
                try {
                    val res = client.answer(id, body)
                    res.optString("heard").takeIf { it.isNotBlank() }?.let { io.line("you", it) }
                    log("answer", mapOf("verdict" to res.optString("verdict")))
                } catch (e: Exception) {
                    io.line("error", e.message ?: e.toString())
                    log("answer-fail", mapOf("msg" to e.toString()))
                }
            }
        } else {
            turnExec.submit { runTurn(body, null) }
        }
    }

    /** One turn: a recording ([body]) or typed [text]. */
    private fun runTurn(body: ByteArray?, text: String?) {
        busy = true
        var replied = false
        io.status("Sending…")
        try {
            for (attempt in 1..3) {
                try {
                    val events = ArrayList<TurnEvent>()
                    val handle = { ev: TurnEvent -> events.add(ev); onEvent(ev) }
                    if (body != null) client.turn(body, handle) else client.turnText(text!!, handle)
                    val done = events.lastOrNull { it is TurnEvent.Done } as TurnEvent.Done?
                    replied = done != null && !done.cancelled && events.none { it is TurnEvent.Error }
                        && events.any { it is TurnEvent.Say } && body != null
                    break
                } catch (e: HttpError) {
                    // 409: the interrupted turn hasn't finished releasing yet
                    if (e.code != 409 || attempt == 3) throw e
                    Thread.sleep(1000L * attempt)
                }
            }
        } catch (e: InterruptedException) {
            return
        } catch (e: Exception) {
            if (!closed) {
                io.beep(Beep.FAIL)
                io.line("error", e.message ?: e.toString())
                log("turn-fail", mapOf("msg" to e.toString()))
            }
        } finally {
            if (!closed) io.status(IDLE)
            if (pending != null) { pending = null; io.question(null) }
            // A spoken message got a spoken reply: listen for the answer to it
            // (armed before busy clears, so the mic thread can't miss it).
            if (replied && !closed) arm(null)
            busy = false
        }
    }

    private fun arm(questionId: String?) {
        if (autoListenMs <= 0) return
        autoFor = questionId
        autoArmed = true
    }

    private fun onEvent(ev: TurnEvent) {
        if (closed) return
        when (ev) {
            is TurnEvent.Status -> io.status(if (ev.text == "thinking") "Thinking…" else "Transcribing…")
            is TurnEvent.Transcript -> if (ev.text.isNotBlank()) io.line("you", ev.text)
            is TurnEvent.Tool -> io.line("tool", ev.name + if (ev.detail.isNotBlank()) " · " + ev.detail else "")
            is TurnEvent.Say -> {
                io.line("jarvis", ev.text)
                io.status("Speaking…")
                lastSay = ev.text.trim()
                try { io.play(client.fetch(ev.audio)) } catch (e: Exception) { log("audio-fail", mapOf("msg" to e.toString())) }
                // The question has now been queued to be spoken: listen for the
                // answer once it has played. (The confirm event comes first.)
                val id = pending
                if (id != null && lastSay == pendingQuestion.trim()) arm(id)
            }
            is TurnEvent.Confirm -> {
                pendingQuestion = ev.question
                pending = ev.id
                nextReminder = clock() + reminderMs
                io.line("tool", "❓ " + ev.question + if (ev.detail.isNotBlank()) "\n" + ev.detail else "")
                io.question(ev.question)
                io.beep(Beep.QUESTION)
                io.status(QUESTION_WAITING)
                if (lastSay == ev.question.trim()) arm(ev.id)
            }
            is TurnEvent.Confirmed -> {
                if (pending == ev.id) { pending = null; io.question(null) }
                if (autoFor == ev.id) autoArmed = false
                io.line("tool", when (ev.verdict) {
                    "yes" -> "✓ approved"
                    "other" -> "↪ not a yes or no: passed on as your message"
                    else -> "✗ not approved"
                })
                io.status("Thinking…")
            }
            is TurnEvent.Error -> { io.beep(Beep.FAIL); io.line("error", ev.message) }
            is TurnEvent.Done -> {
                if (ev.cancelled) io.line("tool", "stopped")
                // After a voice command the chat or the model may be different: a
                // blank info line makes the screen read them back.
                (infoLine(ev) ?: "".takeIf { ev.chatChanged })?.let { io.info(it) }
            }
            TurnEvent.Ping, is TurnEvent.Unknown -> {}
        }
    }

    /** A diagnostic line in the server's journal, sent off the calling thread (never the UI one). */
    fun log(event: String, fields: Map<String, Any?> = emptyMap()) {
        try { logExec.submit { client.log(event, fields) } } catch (_: java.util.concurrent.RejectedExecutionException) {}
    }

    private fun beat(level: Double, ms: Double) {
        beatMs += ms
        if (level > beatMax) beatMax = level
        if (beatMs < 10_000) return
        log("wake-beat", mapOf("audioS" to beatMs / 1000, "maxRms" to beatMax, "sent" to beatSent,
            "floor" to (gate.floor ?: 0.0), "busy" to busy, "pending" to (pending != null), "rec" to (recording != null),
            "offline" to offline))
        beatMs = 0.0; beatMax = 0.0; beatSent = 0
    }

    companion object {
        const val IDLE = "Say \"hey Jarvis\""
        const val QUESTION_WAITING = "❓ Question: yes or no?"
        const val OFFLINE = "Can't reach the PC…"

        /** "430k tokens · this reply 27¢ · opus" from a turn's done event, or null. */
        fun infoLine(ev: TurnEvent.Done): String? {
            val parts = ArrayList<String>()
            ev.context?.let { parts += tokens(it) + " tokens" }
            ev.cost?.let { parts += "this reply " + money(it) }
            ev.model?.let { parts += it.removePrefix("claude-") }
            return parts.takeIf { it.isNotEmpty() }?.joinToString(" · ")
        }

        fun tokens(n: Long): String = when {
            n >= 1_000_000 -> String.format(java.util.Locale.ROOT, "%.1fM", n / 1e6)
            n >= 1_000 -> "${(n + 500) / 1000}k"
            else -> n.toString()
        }

        fun money(usd: Double): String = if (usd < 1.0) "${Math.round(usd * 100)}¢" else String.format(java.util.Locale.ROOT, "$%.2f", usd)
    }
}
