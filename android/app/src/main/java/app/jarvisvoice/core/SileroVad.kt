package app.jarvisvoice.core

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import java.nio.FloatBuffer
import java.nio.LongBuffer

/** Says whether a frame of the message is speech. [reset] at the start of each message. */
interface SpeechDetector {
    fun reset()
    fun isSpeech(frame: ShortArray, n: Int = frame.size): Boolean
}

/**
 * Silero VAD (v6.2.3, MIT, github.com/snakers4/silero-vad), a small neural
 * speech detector, run on the phone through ONNX Runtime.
 *
 * Why (25 Sep 2026, in the car): the loudness rule in [Endpointer] counts a
 * frame as speech when it is 3x the background. Road noise measured 0.02-0.1
 * RMS, 30-100x a quiet room, and the voice was only 1.5-3x above it, so most
 * words read as silence: 7 of 20 messages were cut off mid-sentence and one was
 * "didn't hear anything". Lowering the multiplier, waiting longer or high-pass
 * filtering the rumble didn't separate the two on those recordings. Silero did:
 * all 7 cut-off recordings end in speech, and every finished message and every
 * noise-only clip ends in non-speech.
 *
 * The model reads 512 samples (32 ms) at a time with 64 samples of context and
 * carries a recurrent state, so frames of any size are buffered into 512-sample
 * windows. A frame is speech if the detector was in speech during any window
 * that ended in it. Hysteresis as in Silero's own code: speech starts at
 * [onThreshold] and only stops below [offThreshold].
 */
class SileroVad(
    model: ByteArray,
    private val onThreshold: Float = 0.5f,
    private val offThreshold: Float = 0.35f,
) : SpeechDetector, AutoCloseable {
    private val env = OrtEnvironment.getEnvironment()
    private val session: OrtSession = env.createSession(model, OrtSession.SessionOptions().apply {
        setIntraOpNumThreads(1); setInterOpNumThreads(1)
    })
    private val sr = OnnxTensor.createTensor(env, LongBuffer.wrap(longArrayOf(RATE.toLong())), longArrayOf())
    private var state = FloatArray(2 * 128)
    private val context = FloatArray(CONTEXT)
    private val pending = FloatArray(WINDOW)
    private var pendingN = 0
    private var speaking = false

    /** The last window's speech probability, for diagnostics. */
    var lastProb = 0f
        private set

    override fun reset() {
        state = FloatArray(2 * 128)
        context.fill(0f)
        pendingN = 0
        speaking = false
        lastProb = 0f
    }

    override fun isSpeech(frame: ShortArray, n: Int): Boolean {
        var any = false
        for (i in 0 until n) {
            pending[pendingN++] = frame[i] / 32768f
            if (pendingN == WINDOW) {
                val p = infer()
                lastProb = p
                speaking = if (speaking) p >= offThreshold else p >= onThreshold
                any = any || speaking
                pendingN = 0
            }
        }
        return any || speaking
    }

    private fun infer(): Float {
        val input = FloatArray(CONTEXT + WINDOW)
        context.copyInto(input)
        pending.copyInto(input, CONTEXT)
        pending.copyInto(context, 0, WINDOW - CONTEXT, WINDOW)
        OnnxTensor.createTensor(env, FloatBuffer.wrap(input), longArrayOf(1, input.size.toLong())).use { x ->
            OnnxTensor.createTensor(env, FloatBuffer.wrap(state), longArrayOf(2, 1, 128)).use { s ->
                session.run(mapOf("input" to x, "state" to s, "sr" to sr)).use { out ->
                    @Suppress("UNCHECKED_CAST")
                    val prob = (out[0].value as Array<FloatArray>)[0][0]
                    @Suppress("UNCHECKED_CAST")
                    val next = out[1].value as Array<Array<FloatArray>>
                    state = FloatArray(2 * 128) { next[it / 128][0][it % 128] }
                    return prob
                }
            }
        }
    }

    override fun close() {
        sr.close()
        session.close()
    }

    companion object {
        const val WINDOW = 512
        const val CONTEXT = 64
    }
}
