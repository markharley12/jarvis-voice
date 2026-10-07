package app.jarvisvoice.core

import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Before
import org.junit.Test
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * The real Session, fed piper-spoken audio in real time, against the REAL
 * wake-word detector (a voice_agent_server test instance), with Claude's side
 * faked by [FakeServer] so no turn ever runs Claude.
 *
 * Needs two environment variables, set by tools/integration.sh; skipped without:
 *   JARVIS_SERVER    base URL of a test server, e.g. http://127.0.0.1:8799/voice
 *   JARVIS_FIXTURES  directory of WAVs from tools/make_test_audio.py
 */
class SessionIntegrationTest {
    private val realBase = System.getenv("JARVIS_SERVER")
    private val fixtures = System.getenv("JARVIS_FIXTURES")
    private lateinit var fake: FakeServer
    private lateinit var io: FakeIo
    private lateinit var session: Session
    private var vad: SileroVad? = null

    @Before fun setUp() {
        assumeTrue("set JARVIS_SERVER and JARVIS_FIXTURES (tools/integration.sh)", realBase != null && fixtures != null)
    }

    @After fun tearDown() {
        if (::session.isInitialized) session.close()
        if (::fake.isInitialized) fake.close()
        vad?.close()
    }

    private fun start(confirmFirst: Boolean = false, holdMs: Long = 0, autoMs: Long = 0) {
        fake = FakeServer(realBase!!, confirmFirst, holdMs)
        io = FakeIo()
        // With the speech detector, as on the phone since v0.6
        vad = SileroVad(java.io.File("src/main/assets/silero_vad.onnx").readBytes())
        session = Session(Client(fake.base), io, reminderMs = 1500, speech = vad, autoListenMs = autoMs)
        session.start()
        Thread.sleep(3000)          // the detector's warm-up
    }

    /** Play a fixture into the session at real speed, then let the network settle. */
    private fun play(name: String, settleMs: Long = 3000) {
        val bytes = File(fixtures, "$name.wav").readBytes()
        val info = parseWav(bytes)
        val pcm = ShortArray(info.dataSize / 2)
        ByteBuffer.wrap(bytes, info.dataOffset, info.dataSize).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer().get(pcm)
        val frame = RATE / 10
        var t = System.nanoTime()
        for (i in 0 until pcm.size / frame) {
            session.onFrame(pcm.copyOfRange(i * frame, (i + 1) * frame))
            t += 100_000_000
            val wait = (t - System.nanoTime()) / 1_000_000
            if (wait > 0) Thread.sleep(wait)
        }
        // keep feeding room noise while waiting, as a live mic would
        val end = System.currentTimeMillis() + settleMs
        val quiet = ShortArray(frame) { ((if (it % 2 == 0) 1 else -1) * 30).toShort() }
        while (System.currentTimeMillis() < end) { session.onFrame(quiet.copyOf()); Thread.sleep(100) }
    }

    @Test fun wake_then_talk_straight_on_sends_the_message() {
        start()
        play("wake-talk-on", settleMs = 5000)
        assertEquals(io.beeps.toString(), 1, fake.turns.size)
        assertTrue("recorded ${fake.turns[0]} bytes", fake.turns[0] > 5 * 32000)
        assertEquals(listOf(Beep.LISTEN, Beep.SENT), io.beeps.take(2))
        assertTrue("the reply audio was played", io.played.isNotEmpty())
    }

    /** At the level the phone's mic really gives. On 24 Sep a sentence was cut
     *  off 3.3s in and another "didn't hear anything": the speech bar (0.015)
     *  was above most of the phone's speech (0.005-0.017). */
    @Test fun quiet_phone_level_speech_is_sent_whole() {
        start()
        play("quiet-talk-on", settleMs = 5000)
        assertEquals(io.beeps.toString(), 1, fake.turns.size)
        assertTrue("recorded ${fake.turns[0]} bytes: cut off?", fake.turns[0] > 8 * 32000)
    }

    /** Soft chatter, then "Hey Jarvis" and a long soft message. On 24 Sep the
     *  noise floor crept up during talking and cut messages off 3-4s in. */
    @Test fun long_soft_message_after_chatter_is_sent_whole() {
        start()
        play("chatter-then-wake", settleMs = 5000)
        assertEquals(io.beeps.toString(), 1, fake.turns.size)
        assertTrue("recorded ${fake.turns[0] / 32000.0}s: cut off?", fake.turns[0] > 9 * 32000)
    }

    @Test fun wake_then_silence_gives_up_and_sends_nothing() {
        start()
        play("wake-silence")
        assertEquals(0, fake.turns.size)
        assertEquals(listOf(Beep.LISTEN, Beep.FAIL), io.beeps.take(2))
    }

    @Test fun ordinary_speech_never_wakes() {
        start()
        play("no-wake")
        assertTrue(io.beeps.toString(), Beep.LISTEN !in io.beeps)
        assertEquals(0, fake.turns.size)
    }

    /** A question from Claude: the next "Hey Jarvis" records the answer, sent with
     *  the question's id; a reminder beep repeats while it waits (24 Sep fix). */
    @Test fun question_is_answered_and_reminded() {
        start(confirmFirst = true)
        play("wake-talk-on", settleMs = 4000)            // the message; the fake turn asks a question
        assertEquals(1, fake.turns.size)
        assertTrue("question pending", session.pending != null)
        val reminders = io.beeps.count { it == Beep.QUESTION }
        assertTrue("question beep + at least one reminder, got $reminders", reminders >= 2)
        play("wake-yes", settleMs = 4000)
        assertEquals(listOf("q1"), fake.answers)
        assertEquals("no second turn: it was an answer", 1, fake.turns.size)
    }

    /** "Hey Jarvis" while Claude is working interrupts it (as a button press does). */
    @Test fun wake_while_busy_interrupts() {
        start(holdMs = 20_000)
        play("double-wake", settleMs = 6000)
        assertTrue("stop was sent", fake.stops.get() >= 1)
        assertTrue("the interrupted message is followed by the new one: ${fake.turns}", fake.turns.size >= 1)
    }

    /** v0.7 auto-listen, with the real wake word and the real speech detector:
     *  after the reply the mic opens by itself (listening beep), the silence
     *  that follows closes it with the sent tone, and nothing more is sent. */
    @Test fun auto_listen_after_a_real_turn_closes_on_silence() {
        start(autoMs = 2_000)
        play("wake-talk-on", settleMs = 7000)
        assertEquals(io.beeps.toString(), 1, fake.turns.size)
        assertEquals(listOf(Beep.LISTEN, Beep.SENT, Beep.LISTEN, Beep.SENT), io.beeps.take(4))
        assertTrue("the second listen was the automatic one", fake.events.contains("auto-listen"))
        assertTrue(fake.events.contains("auto-listen-closed"))
    }

    class FakeIo : Io {
        val beeps = CopyOnWriteArrayList<Beep>()
        val played = CopyOnWriteArrayList<ByteArray>()
        val statuses = CopyOnWriteArrayList<String>()
        override fun beep(kind: Beep) { beeps.add(kind) }
        override fun play(wav: ByteArray) { parseWav(wav); played.add(wav) }
        override fun silence() {}
        override fun status(text: String) { statuses.add(text) }
    }

    /** Stands in for the voice server: /api/wake goes to the real one, the rest is faked. */
    class FakeServer(realBase: String, private val confirmFirst: Boolean, private val holdMs: Long) {
        private val real = Client(realBase)
        val turns = CopyOnWriteArrayList<Int>()
        val answers = CopyOnWriteArrayList<String>()
        val stops = AtomicInteger()
        val events = CopyOnWriteArrayList<String>()
        @Volatile private var answered = CountDownLatch(1)
        @Volatile private var stopped = CountDownLatch(1)
        private val clip = wav(ShortArray(1600))

        private val http = MiniHttp { req, res ->
            val p = req.path
            when {
                p.endsWith("/api/wake") -> {
                    val pcm = ShortArray(req.body.size / 2)
                    ByteBuffer.wrap(req.body).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer().get(pcm)
                    val r = real.wake(pcm, req.header("X-Wake-Reset") == "1")
                    res.send(200, JSONObject().put("hit", r.hit).put("score", r.score).toString())
                }
                p.endsWith("/api/turn") -> {
                    turns.add(req.body.size)
                    res.start(200, "application/x-ndjson")
                    fun send(o: JSONObject) = res.write((o.toString() + "\n").toByteArray())
                    send(JSONObject().put("type", "transcript").put("text", "(test)"))
                    send(JSONObject().put("type", "say").put("text", "Test reply.").put("audio", "/voice/audio/1.wav"))
                    if (confirmFirst && answers.isEmpty()) {
                        answered = CountDownLatch(1)
                        send(JSONObject().put("type", "confirm").put("id", "q1").put("question", "I'd like to run ls. Yes or no?").put("detail", "ls"))
                        answered.await(30, TimeUnit.SECONDS)
                        send(JSONObject().put("type", "confirmed").put("id", "q1").put("verdict", "yes"))
                    }
                    if (holdMs > 0 && stops.get() == 0) {
                        stopped = CountDownLatch(1)
                        stopped.await(holdMs, TimeUnit.MILLISECONDS)
                        send(JSONObject().put("type", "done").put("cancelled", stopped.count == 0L))
                    } else send(JSONObject().put("type", "done"))
                }
                p.endsWith("/api/answer") -> {
                    answers.add(req.header("X-Confirm-Id") ?: "")
                    answered.countDown()
                    res.send(200, """{"verdict": "yes", "heard": "Yes, go ahead."}""")
                }
                p.endsWith("/api/stop") -> { stops.incrementAndGet(); stopped.countDown(); res.send(200, """{"ok": true}""") }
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
