package app.jarvisvoice.core

import kotlin.math.max

/** The quietest a 100 ms frame can be and still count as speech (see [Endpointer]). */
const val MIN_SPEECH = 0.004

/**
 * Decides when a spoken message has ended: after speech has been heard,
 * [endpointMs] of quiet ends it; no speech at all for [noSpeechMs] gives up;
 * [maxMs] is a hard cap. "Speech" is anything 3x above the room's noise
 * floor ([NoiseFloor]: the quietest moment of the last 3s), so a noisy street
 * doesn't read as endless speech.
 *
 * Ported from the web page's startRecording(), including its one hard lesson
 * (24 Sep 2026): the floor must NOT start from the first frame when that frame
 * may already be speech (after a wake word you often talk straight on). Pass
 * [seedFloor] from the wake-word listener, which has been measuring the room
 * all along. Starting from speech made nothing count as loud, and messages
 * gave up after 8s while the user was talking.
 *
 * [minLevel] is the quietest a frame can be and still count as speech. The
 * web page uses 0.015, but its mic has automatic gain; the app's
 * VOICE_RECOGNITION source doesn't, and on a Pixel 7 Pro normal speech measured
 * 0.005-0.017 per 100 ms against a quiet room's 0.0007 (24 Sep 2026). At 0.015
 * one frame per message counted as speech: a sentence was cut off 3.3s in, and
 * another gave up with "didn't hear anything". The 3x-floor rule still handles
 * noisy rooms.
 *
 * In a car none of that is enough: road noise sits close to speech level
 * (25 Sep 2026, see [SileroVad]), so [feed] takes the speech detector's verdict
 * when there is one and uses the loudness rule only as a fallback.
 */
class Endpointer(
    seedFloor: Double? = null,
    private val minLevel: Double = MIN_SPEECH,
    private val endpointMs: Double = 1500.0,
    private val noSpeechMs: Double = 8000.0,
    private val maxMs: Double = 90000.0,
) {
    private val noise = NoiseFloor(seedFloor)
    val floor: Double? get() = noise.value
    var heard = false
        private set
    private var quietMs = 0.0
    private var totalMs = 0.0
    var ended = false
        private set

    /** Feed one frame's level, and [speech] from a [SpeechDetector] if there is
     *  one. Returns true on the frame that ends the message. */
    fun feed(level: Double, ms: Double, speech: Boolean? = null): Boolean {
        if (ended) return false
        totalMs += ms
        val f = noise.add(level, ms)
        val loud = speech ?: (level > max(minLevel, f * 3))
        if (loud) { heard = true; quietMs = 0.0 } else quietMs += ms
        val done = (heard && quietMs >= endpointMs) || (!heard && totalMs >= noSpeechMs) || totalMs >= maxMs
        if (done) ended = true
        return done
    }
}
