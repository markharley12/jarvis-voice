package app.jarvisvoice.core

import org.junit.AfterClass
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test
import java.io.File

/**
 * The car (25 Sep 2026): road noise at 0.02-0.1 RMS, speech only 1.5-3x above
 * it, and the loudness rule cut 7 of 20 messages off mid-sentence. These run
 * the real Silero model (desktop ONNX Runtime) over piper speech mixed into
 * road noise at the measured levels (tools/make_test_audio.py). The fixture
 * tests skip without JARVIS_FIXTURES (tools/integration.sh sets it).
 */
class CarTest {
    companion object {
        private val vad = SileroVad(File("src/main/assets/silero_vad.onnx").readBytes())
        @JvmStatic @AfterClass fun closeVad() = vad.close()
    }

    private val fixtures = System.getenv("JARVIS_FIXTURES")

    private fun pcm(name: String): ShortArray {
        assumeTrue("set JARVIS_FIXTURES (tools/integration.sh)", fixtures != null)
        val bytes = File(fixtures, "$name.wav").readBytes()
        val info = parseWav(bytes)
        return ShortArray(info.dataSize / 2) { i ->
            ((bytes[info.dataOffset + 2 * i].toInt() and 0xff) or (bytes[info.dataOffset + 2 * i + 1].toInt() shl 8)).toShort()
        }
    }

    /** Feed 100 ms frames; the time (s) the message ends, or null. */
    private fun endsAt(pcm: ShortArray, useVad: Boolean, seed: Double): Pair<Double?, Boolean> {
        val e = Endpointer(seedFloor = seed)
        vad.reset()
        var t = 0.0
        for (i in 0 until pcm.size / 1600) {
            val f = pcm.copyOfRange(i * 1600, (i + 1) * 1600)
            t += 0.1
            if (e.feed(rms(f), 100.0, if (useVad) vad.isSpeech(f) else null)) return t to e.heard
        }
        return null to e.heard
    }

    private fun speechSpan(): Pair<Double, Double> =
        File(fixtures, "car-talk.txt").readText().trim().split(" ").map { it.toDouble() }.let { it[0] to it[1] }

    @Test fun silero_loads_and_hears_no_speech_in_silence() {
        vad.reset()
        assertFalse((0 until 30).any { vad.isSpeech(ShortArray(1600)) })
    }

    /** The bug itself: if this starts passing, the fixture no longer reproduces it. */
    @Test fun car_loudness_rule_cuts_the_message_off() {
        val pcm = pcm("car-talk")
        val (_, end) = speechSpan()
        val (at, _) = endsAt(pcm, useVad = false, seed = 0.05)
        assertNotNull(at)
        assertTrue("the fixture no longer reproduces the car cut-off (ended ${at}s, speech to ${end}s)", at!! < end)
    }

    @Test fun car_silero_waits_for_the_end_of_the_message() {
        val pcm = pcm("car-talk")
        val (_, end) = speechSpan()
        val (at, heard) = endsAt(pcm, useVad = true, seed = 0.05)
        assertTrue(heard)
        assertNotNull("never ended: road noise read as speech", at)
        assertTrue("cut off at ${at}s, speech runs to ${end}s", at!! >= end + 1.4)
        assertTrue("took until ${at}s to end, speech stopped at ${end}s", at <= end + 2.5)
    }

    @Test fun car_noise_alone_is_not_speech() {
        val (at, heard) = endsAt(pcm("car-noise"), useVad = true, seed = 0.05)
        assertFalse("road noise counted as speech", heard)
        assertEquals(8.0, at!!, 0.05)                 // gives up, "didn't hear anything"
    }

    /** Indoors at the phone mic's real, un-gained level (24 Sep): Silero must
     *  still hear it, since it now decides for every message, not just in cars. */
    @Test fun quiet_room_speech_still_heard_to_the_end() {
        val pcm = pcm("quiet-talk-on")
        val skip = (3.2 * RATE).toInt()             // after "Hey Jarvis", as the recording starts
        val (loudness, _) = endsAt(pcm.copyOfRange(skip, pcm.size), useVad = false, seed = 0.0008)
        val (silero, heard) = endsAt(pcm.copyOfRange(skip, pcm.size), useVad = true, seed = 0.0008)
        assertTrue(heard)
        assertNotNull(silero)
        assertTrue("Silero ended at ${silero}s, the loudness rule at ${loudness}s", silero!! >= loudness!! - 0.3)
    }
}
