package app.jarvisvoice.core

import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.math.PI
import kotlin.math.sin

/**
 * The v0.7 behaviour of [Session], against a fake server (no network, no
 * Claude, no wake word). Frames are fed by hand, so each test runs in a
 * couple of seconds of real time and says exactly what was heard when.
 *
 * Auto-listen (30 Sep 2026): after a spoken reply has finished playing
 * the mic opens by itself with the listening beep; if nothing is said within
 * the window it closes with the "sent" tone (the preferred sound, not the
 * error buzz) and sends nothing. Also after a yes/no question, for the answer.
 */
class SessionTest {
    private val fake = Fake()
    private val io = FakeIo()
    private lateinit var session: Session

    @After fun tearDown() {
        if (::session.isInitialized) session.close()
        fake.close()
    }

    private fun start(autoMs: Long = 1_000) {
        session = Session(Client(fake.base), io, autoListenMs = autoMs, reminderMs = 60_000, probeMs = 300)
    }

    private fun tone(ms: Int, amp: Double = 0.3) =
        ShortArray(RATE * ms / 1000) { (sin(2 * PI * 220 * it / RATE) * amp * 32767).toInt().toShort() }

    private fun quiet(ms: Int) = ShortArray(RATE * ms / 1000) { ((if (it % 2 == 0) 1 else -1) * 30).toShort() }

    /** Feed audio in 100 ms frames, as the mic loop does, without waiting between them. */
    private fun feed(vararg parts: ShortArray) {
        for (p in parts) for (i in 0 until p.size / (RATE / 10)) session.onFrame(p.copyOfRange(i * RATE / 10, (i + 1) * RATE / 10))
    }

    private fun waitFor(what: String, ms: Long = 5_000, cond: () -> Boolean) {
        val until = System.currentTimeMillis() + ms
        while (!cond()) {
            if (System.currentTimeMillis() > until) throw AssertionError("timed out waiting for: $what (beeps ${io.beeps}, lines ${io.lines})")
            Thread.sleep(20)
        }
    }

    /** "Hey Jarvis" (the Talk button) and a spoken message. */
    private fun speak() {
        session.talk()
        feed(quiet(100), tone(1_000), quiet(1_700))
    }

    /** A spoken message and its whole reply. */
    private fun spokenTurn() {
        speak()
        waitFor("the turn to finish") { fake.turns.size >= 1 && !session.busy }
    }

    private fun waitArmed() = waitFor("auto-listen armed") { session.autoListenArmed }

    @Test fun auto_listen_opens_after_the_reply_and_closes_quietly() {
        start()
        io.playingNow = true                          // the reply is still coming out of the headphones
        spokenTurn()
        val before = io.beeps.size
        feed(quiet(500))
        assertEquals("nothing while the reply plays", before, io.beeps.size)
        io.playingNow = false
        feed(quiet(100))
        assertEquals("the listening beep as the mic opens", Beep.LISTEN, io.beeps.last())
        assertTrue(io.statuses.last().startsWith("Listening"))
        feed(quiet(1_200))
        assertEquals("closed with the sent tone, not the error buzz", Beep.SENT, io.beeps.last())
        assertTrue(Beep.FAIL !in io.beeps)
        Thread.sleep(300)
        assertEquals("nothing was sent", 1, fake.turns.size)
        assertTrue("no 'didn't hear anything' line", io.lines.none { it.contains("didn't hear") })
        assertTrue(fake.events.contains("auto-listen") || waitLog("auto-listen"))
    }

    private fun waitLog(e: String): Boolean { waitFor("log $e") { fake.events.contains(e) }; return true }

    @Test fun auto_listen_sends_what_is_said() {
        start()
        spokenTurn()
        waitArmed()
        feed(quiet(100))                              // opens
        assertEquals(Beep.LISTEN, io.beeps.last())
        feed(quiet(300), tone(1_200), quiet(1_700))   // starts talking within the window
        waitFor("the second turn") { fake.turns.size == 2 }
        assertEquals(listOf(Beep.LISTEN, Beep.SENT, Beep.LISTEN, Beep.SENT), io.beeps.take(4))
    }

    @Test fun auto_listen_off_means_off() {
        start(autoMs = 0)
        spokenTurn()
        feed(quiet(2_000))
        assertEquals("only the first message's beeps", listOf(Beep.LISTEN, Beep.SENT), io.beeps.toList())
    }

    @Test fun no_auto_listen_after_a_typed_message() {
        start()
        session.sendText("hello there")
        waitFor("the typed turn") { fake.turns.size == 1 && !session.busy }
        assertEquals("application/json", fake.types[0])
        feed(quiet(2_000))
        assertTrue("typing means he can't talk just now: ${io.beeps}", Beep.LISTEN !in io.beeps)
    }

    @Test fun auto_listen_for_the_answer_to_a_question() {
        fake.ask = true
        start()
        speak()                                       // the reply asks a yes/no question and waits
        waitFor("the question") { session.pending != null }
        waitArmed()                                   // once the question's audio is queued
        feed(quiet(100))
        assertEquals("listening for the answer", Beep.LISTEN, io.beeps.last())
        feed(quiet(200), tone(600), quiet(1_700))
        waitFor("the spoken answer") { fake.answers.size == 1 }
        assertEquals("q1", fake.answers[0])
        assertEquals("one turn: that was an answer, not a message", 1, fake.turns.size)
    }

    @Test fun yes_and_no_buttons_answer_the_question() {
        fake.ask = true
        start(autoMs = 0)
        speak()
        waitFor("the question") { session.pending != null }
        assertEquals("the screen shows the question", "I'd like to run ls. Yes or no?", io.questions.last())
        session.answer(yes = true)
        waitFor("the answer") { fake.answerBodies.size == 1 }
        assertEquals("yes", JSONObject(fake.answerBodies[0]).getString("decision"))
        waitFor("the turn to end") { !session.busy }
        assertEquals("the buttons go away", null, io.questions.last())
    }

    @Test fun typed_words_answer_a_waiting_question() {
        fake.ask = true
        start(autoMs = 0)
        speak()
        waitFor("the question") { session.pending != null }
        session.sendText("no, use the other folder")
        waitFor("the answer") { fake.answerBodies.size == 1 }
        assertEquals("no, use the other folder", JSONObject(fake.answerBodies[0]).getString("text"))
        assertEquals("not a new turn", 1, fake.turns.size)
    }

    @Test fun a_typed_message_while_busy_is_refused_not_queued() {
        fake.holdMs = 1_500
        start(autoMs = 0)
        session.sendText("first")
        session.sendText("second")
        waitFor("the first turn") { fake.turns.size == 1 && !session.busy }
        Thread.sleep(200)
        assertEquals(1, fake.turns.size)
        assertTrue(io.lines.any { it.startsWith("error:") && it.contains("Still working") })
    }

    /** 30 Sep 2026, 13:59: the phone lost the tailnet, "Hey Jarvis" silently
     *  stopped working, and nobody could tell why. Now it buzzes and says so,
     *  and two quick beeps say when the PC is back. */
    @Test fun losing_the_pc_is_said_out_loud_and_so_is_getting_it_back() {
        start(autoMs = 0)
        fake.down = true
        feed(quiet(2_000), tone(800), quiet(1_500))   // sound worth sending to the wake word
        waitFor("offline") { session.offline }
        assertEquals(Beep.FAIL, io.beeps.last())
        assertEquals(Session.OFFLINE, io.statuses.last())
        assertTrue(io.lines.any { it.contains("Can't reach the PC") })
        val wakesWhileDown = fake.wakes.get()
        feed(tone(800), quiet(1_500))
        assertEquals("nothing more is sent while it's down", wakesWhileDown, fake.wakes.get())
        fake.down = false
        val until = System.currentTimeMillis() + 5_000
        while (session.offline && System.currentTimeMillis() < until) { feed(quiet(100)); Thread.sleep(50) }
        assertFalse("back online", session.offline)
        assertEquals(Beep.ONLINE, io.beeps.last())
        assertEquals(Session.IDLE, io.statuses.last())
        assertTrue(io.lines.any { it.contains("connected to the PC again") })
    }

    @Test fun info_line_from_the_done_event() {
        assertEquals("430k tokens · this reply 27¢ · opus-5-5",
            Session.infoLine(TurnEvent.Done(false, 0.27, 430_003, "claude-opus-5-5")))
        assertEquals("1.2M tokens · this reply $1.50",
            Session.infoLine(TurnEvent.Done(false, 1.5, 1_200_000, null)))
        assertEquals(null, Session.infoLine(TurnEvent.Done(false)))
        assertEquals(TurnEvent.Done(false, 0.05, 1210, "claude-sonnet-fake"), TurnEvent.parse(
            """{"type": "done", "session": "x", "ms": 1234, "cost": 0.05, "cost_total": 0.1, "context": 1210, "model": "claude-sonnet-fake"}"""))
        assertEquals("an older server's done has none of it", TurnEvent.Done(false),
            TurnEvent.parse("""{"type": "done", "session": "x", "ms": 1, "cost": null}"""))
    }

    class FakeIo : Io {
        val beeps = CopyOnWriteArrayList<Beep>()
        val statuses = CopyOnWriteArrayList<String>()
        val lines = CopyOnWriteArrayList<String>()
        val questions = CopyOnWriteArrayList<String?>()
        @Volatile var playingNow = false
        override fun beep(kind: Beep) { beeps.add(kind) }
        override fun play(wav: ByteArray) {}
        override fun silence() {}
        override fun playing() = playingNow
        override fun status(text: String) { statuses.add(text) }
        override fun line(who: String, text: String) { lines.add("$who: $text") }
        override fun question(question: String?) { questions.add(question) }
    }

    /** The server's side, faked: a reply that's spoken, optionally a question first. */
    class Fake {
        val turns = CopyOnWriteArrayList<Int>()
        val types = CopyOnWriteArrayList<String>()
        val answers = CopyOnWriteArrayList<String>()
        val answerBodies = CopyOnWriteArrayList<String>()
        val events = CopyOnWriteArrayList<String>()
        val wakes = java.util.concurrent.atomic.AtomicInteger()
        @Volatile var ask = false
        @Volatile var holdMs = 0L
        @Volatile var down = false
        @Volatile private var answered = CountDownLatch(1)
        private val clip = wav(ShortArray(1600))

        private val http = MiniHttp { req, res ->
            val p = req.path
            if (down && !p.endsWith("/api/log")) throw MiniHttp.Drop()   // connection dropped, no reply
            when {
                p.endsWith("/api/wake") -> { wakes.incrementAndGet(); res.send(200, """{"hit": false, "score": 0.01}""") }
                p.endsWith("/api/state") -> res.send(200, """{"stt": "whisper"}""")
                p.endsWith("/api/turn") -> {
                    turns.add(req.body.size)
                    types.add(req.header("Content-Type") ?: "")
                    res.start(200, "application/x-ndjson")
                    fun send(o: JSONObject) = res.write((o.toString() + "\n").toByteArray())
                    send(JSONObject().put("type", "transcript").put("text", "(test)"))
                    if (holdMs > 0) Thread.sleep(holdMs)
                    if (ask && answers.isEmpty() && answerBodies.isEmpty()) {
                        answered = CountDownLatch(1)
                        val q = "I'd like to run ls. Yes or no?"
                        send(JSONObject().put("type", "confirm").put("id", "q1").put("question", q).put("detail", "ls"))
                        send(JSONObject().put("type", "say").put("text", q).put("audio", "/voice/audio/2.wav"))
                        answered.await(20, TimeUnit.SECONDS)
                        send(JSONObject().put("type", "confirmed").put("id", "q1").put("verdict", "yes"))
                    }
                    send(JSONObject().put("type", "say").put("text", "Test reply.").put("audio", "/voice/audio/1.wav"))
                    send(JSONObject().put("type", "done").put("cost", 0.05).put("context", 1210))
                }
                p.endsWith("/api/answer") -> {
                    if ((req.header("Content-Type") ?: "").startsWith("audio/")) answers.add(req.header("X-Confirm-Id") ?: "")
                    else answerBodies.add(String(req.body))
                    answered.countDown()
                    res.send(200, """{"verdict": "yes", "heard": ""}""")
                }
                p.endsWith("/api/stop") -> res.send(200, """{"ok": true}""")
                p.endsWith("/api/log") -> {
                    events.add(JSONObject(String(req.body)).optString("event"))
                    res.start(204, length = 0)
                }
                p.contains("/voice/audio/") -> res.send(200, clip, "audio/wav")
                else -> res.send(404, """{"error": "not found"}""")
            }
        }
        val base = "http://127.0.0.1:${http.port}/voice"

        fun close() = http.close()
    }
}
