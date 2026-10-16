package app.jarvisvoice.core

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.PI
import kotlin.math.sin

/** Fast checks on the logic ported from the web page. No network, no Android. */
class CoreTest {
    private fun tone(ms: Int, amp: Double): ShortArray =
        ShortArray(RATE * ms / 1000) { (sin(2 * PI * 220 * it / RATE) * amp * 32767).toInt().toShort() }

    private fun quiet(ms: Int, amp: Double = 0.001): ShortArray =
        ShortArray(RATE * ms / 1000) { ((if (it % 2 == 0) 1 else -1) * amp * 32767).toInt().toShort() }

    private fun frames(pcm: ShortArray, size: Int = RATE / 10) = pcm.toList().chunked(size).map { it.toShortArray() }

    private fun Endpointer.run(vararg parts: ShortArray): Boolean {
        for (p in parts) for (f in frames(p)) if (feed(rms(f), msOf(f.size))) return true
        return false
    }

    @Test fun endpointer_sends_after_quiet_following_speech() {
        val e = Endpointer()
        assertTrue(e.run(quiet(300), tone(2000, 0.3), quiet(1700)))
        assertTrue(e.heard)
    }

    @Test fun endpointer_short_pause_does_not_cut_off() {
        val e = Endpointer()
        assertFalse(e.run(quiet(300), tone(1000, 0.3), quiet(800), tone(1000, 0.3)))
    }

    @Test fun endpointer_gives_up_on_silence_after_8s() {
        val e = Endpointer()
        assertFalse(e.run(quiet(7800)))
        assertTrue(e.run(quiet(400)))
        assertFalse(e.heard)
    }

    /** 24 Sep 2026: after "Hey Jarvis" the first frame was already speech, so the
     *  floor started at speech level and the message gave up after 8s. */
    @Test fun endpointer_unseeded_fails_when_starting_mid_speech() {
        val e = Endpointer()
        e.run(tone(6000, 0.3), quiet(3000))
        assertFalse("the bug this guards against has changed shape", e.heard)
    }

    @Test fun endpointer_seeded_from_room_floor_hears_speech_that_started_first() {
        val e = Endpointer(seedFloor = 0.001)
        assertTrue(e.run(tone(6000, 0.3), quiet(1700)))
        assertTrue(e.heard)
    }

    @Test fun endpointer_noisy_street_still_ends() {
        val e = Endpointer()
        assertTrue(e.run(quiet(500, 0.03), tone(2000, 0.2), quiet(1700, 0.03)))
        assertTrue(e.heard)
    }

    /** Speech at the level the app's mic really gives (Pixel 7 Pro, 24 Sep 2026):
     *  syllables at ~0.008 RMS with short gaps. At the old 0.015 bar this was
     *  all "silence": messages were cut off mid-sentence or never heard. */
    private fun phoneSpeech(ms: Int): ShortArray {
        val out = ArrayList<Short>()
        var t = 0
        while (t < ms) { out += tone(250, 0.011).toList(); out += quiet(120, 0.0008).toList(); t += 370 }
        return out.toShortArray()
    }

    @Test fun endpointer_hears_quiet_phone_speech_and_waits_for_the_end() {
        val e = Endpointer(seedFloor = 0.0007)
        assertFalse("ended mid-sentence", e.run(quiet(500, 0.0007), phoneSpeech(4000)))
        assertTrue(e.heard)
        assertTrue("ends after the quiet that follows", e.run(quiet(1700, 0.0007)))
    }

    @Test fun wakegate_opens_for_quiet_phone_speech() {
        val g = WakeGate()
        frames(quiet(2000, 0.0007)).forEach { g.feed(it) }
        assertTrue(frames(phoneSpeech(1000)).flatMap { g.feed(it) }.isNotEmpty())
    }

    /** Soft speech the way the phone hears it: syllables at 2-8x the room,
     *  with only brief dips. With a floor learned from every "not speech"
     *  frame, the soft parts crept it up until speech read as silence (24 Sep:
     *  0.0007 -> 0.0065 while talking; messages cut off 3-4s in). */
    private fun softSpeech(ms: Int): ShortArray {
        val out = ArrayList<Short>()
        var t = 0
        while (t < ms) {
            out += tone(300, 0.009).toList()       // ~0.0064 rms
            out += tone(300, 0.0035).toList()      // ~0.0025 rms: soft, under 3x a crept floor
            out += tone(200, 0.007).toList()
            out += quiet(100, 0.0008).toList()     // a brief gap between words
            t += 900
        }
        return out.toShortArray()
    }

    @Test fun endpointer_floor_does_not_creep_during_long_soft_speech() {
        val e = Endpointer(seedFloor = 0.0015)
        assertFalse("cut off mid-speech", e.run(quiet(300, 0.0008), softSpeech(10_000)))
        assertTrue(e.heard)
        assertTrue(e.run(quiet(1700, 0.0008)))
    }

    @Test fun wakegate_floor_stays_at_room_level_through_chatter() {
        val g = WakeGate()
        frames(quiet(2000, 0.0008)).forEach { g.feed(it) }
        frames(softSpeech(20_000)).forEach { g.feed(it) }
        assertTrue("floor crept to ${g.floor}", g.floor!! < 0.0012)
    }

    @Test fun endpointer_adapts_when_the_room_gets_louder() {
        // walked from a quiet room into a noisy street: must still end, not run to 90s
        val e = Endpointer(seedFloor = 0.0008)
        assertTrue("never ended", e.run(tone(2000, 0.3), quiet(8000, 0.02)))
    }

    @Test fun wakegate_silence_sends_nothing() {
        val g = WakeGate()
        val out = frames(quiet(10_000)).flatMap { g.feed(it) }
        assertTrue(out.isEmpty())
    }

    @Test fun wakegate_sends_preroll_speech_and_hang_then_stops() {
        val g = WakeGate()
        val out = frames(quiet(3000)).flatMap { g.feed(it) } +
            frames(tone(1000, 0.3)).flatMap { g.feed(it) } +
            frames(quiet(3000)).flatMap { g.feed(it) }
        assertTrue(out.isNotEmpty())
        assertTrue("first chunk starts a stretch", out.first().reset)
        assertTrue("later chunks continue it", out.drop(1).none { it.reset })
        val sentMs = msOf(out.sumOf { it.pcm.size })
        // 1.5s pre-roll + 1s speech + 1.2s hang, give or take a frame each
        assertTrue("sent ${sentMs}ms", sentMs in 3400.0..4000.0)
    }

    @Test fun wakegate_reset_after_drop() {
        val g = WakeGate()
        frames(quiet(2000)).forEach { g.feed(it) }
        val first = frames(tone(600, 0.3)).flatMap { g.feed(it) }
        assertTrue(first.isNotEmpty())
        g.markReset()
        val next = frames(tone(600, 0.3)).flatMap { g.feed(it) }
        assertTrue(next.first().reset)
    }

    @Test fun wav_round_trip() {
        val pcm = tone(250, 0.5)
        val w = wav(pcm)
        val info = parseWav(w)
        assertEquals(RATE, info.sampleRate)
        assertEquals(1, info.channels)
        assertEquals(16, info.bits)
        assertEquals(44, info.dataOffset)
        assertEquals(pcm.size * 2, info.dataSize)
        assertEquals(pcm[10], ((w[44 + 21].toInt() shl 8) or (w[44 + 20].toInt() and 0xff)).toShort())
    }

    @Test fun parse_turn_events() {
        assertEquals(TurnEvent.Say("Hi.", "/voice/audio/1.wav"),
            TurnEvent.parse("""{"type": "say", "text": "Hi.", "audio": "/voice/audio/1.wav"}"""))
        assertEquals(TurnEvent.Confirm("ab12", "I'd like to run ls. Yes or no?", "ls"),
            TurnEvent.parse("""{"type": "confirm", "id": "ab12", "question": "I'd like to run ls. Yes or no?", "detail": "ls", "tool": "Bash"}"""))
        assertEquals(TurnEvent.Confirmed("ab12", "other"), TurnEvent.parse("""{"type": "confirmed", "id": "ab12", "verdict": "other"}"""))
        assertEquals(TurnEvent.Done(true), TurnEvent.parse("""{"type": "done", "cancelled": true, "session": "x"}"""))
        assertEquals(TurnEvent.Ping, TurnEvent.parse("""{"type": "ping"}"""))
        assertTrue(TurnEvent.parse("""{"type": "new-thing"}""") is TurnEvent.Unknown)
    }

    @Test fun parse_settings_with_and_without_approval_levels() {
        val s = Settings.parse(org.json.JSONObject("""{"model": "", "effort": "low", "models": [], "efforts": [],
            "default_model": "opus", "default_effort": "medium", "approval": 3, "approvals": [
            {"id": 1, "label": "Ask for everything", "detail": "Every file read"},
            {"id": 3, "label": "Ask before changes", "detail": "Read-only just happens"}]}"""))
        assertEquals("3", s.approval)
        assertEquals("3: Ask before changes", s.approvalLabel())
        assertEquals("Every file read", s.approvals[0].detail)
        // A server from before approval levels (v0.9): no row, nothing breaks.
        val old = Settings.parse(org.json.JSONObject("""{"model": "", "effort": "", "models": [], "efforts": []}"""))
        assertEquals("", old.approval)
        assertTrue(old.approvals.isEmpty())
    }
}
