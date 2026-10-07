package app.jarvisvoice.android

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioTrack
import android.media.ToneGenerator
import android.media.AudioManager
import app.jarvisvoice.core.Beep
import app.jarvisvoice.core.parseWav
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.atomic.AtomicInteger

/**
 * Plays the reply, one WAV chunk after another, in order. [silence] stops the
 * current chunk and drops the queue (talking over a reply cuts it off).
 *
 * [voiceCall]: when the headset's own mic is in use the headphones are in call
 * mode, so replies go out as call audio; otherwise as media, at music quality.
 */
class Player(private val voiceCall: Boolean) {
    private val queue = LinkedBlockingQueue<Pair<Int, ByteArray>>()
    private val epoch = AtomicInteger(0)
    // Chunks queued or playing. Counted from play() itself, so there's no gap
    // between queueing a chunk and the thread picking it up in which the
    // reply looks finished (auto-listen would open the mic over it).
    private val outstanding = AtomicInteger(0)
    @Volatile private var track: AudioTrack? = null
    @Volatile private var running = true
    @Volatile var playing = false
        private set

    private val thread = Thread({ loop() }, "jarvis-player").apply { isDaemon = true; start() }

    fun play(wav: ByteArray) { outstanding.incrementAndGet(); queue.put(epoch.get() to wav) }

    /** True while any reply audio is queued or playing. */
    fun busy(): Boolean = outstanding.get() > 0

    fun silence() {
        epoch.incrementAndGet()
        val dropped = ArrayList<Pair<Int, ByteArray>>()
        queue.drainTo(dropped)
        outstanding.addAndGet(-dropped.size)
        try { track?.pause(); track?.flush() } catch (_: Exception) {}
    }

    fun close() { running = false; silence(); thread.interrupt() }

    private fun attributes(): AudioAttributes = AudioAttributes.Builder()
        .setUsage(if (voiceCall) AudioAttributes.USAGE_VOICE_COMMUNICATION else AudioAttributes.USAGE_ASSISTANT)
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
        .build()

    private fun loop() {
        while (running) {
            val (e, wav) = try { queue.take() } catch (_: InterruptedException) { return }
            if (e != epoch.get()) { outstanding.decrementAndGet(); continue }
            try {
                val info = parseWav(wav)
                val channelMask = if (info.channels == 2) AudioFormat.CHANNEL_OUT_STEREO else AudioFormat.CHANNEL_OUT_MONO
                val t = AudioTrack.Builder()
                    .setAudioAttributes(attributes())
                    .setAudioFormat(AudioFormat.Builder().setSampleRate(info.sampleRate)
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT).setChannelMask(channelMask).build())
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .setBufferSizeInBytes(maxOf(AudioTrack.getMinBufferSize(info.sampleRate, channelMask, AudioFormat.ENCODING_PCM_16BIT), 8192))
                    .build()
                track = t
                playing = true
                t.play()
                var off = info.dataOffset
                val end = info.dataOffset + info.dataSize
                while (off < end && e == epoch.get() && running) {
                    val n = t.write(wav, off, minOf(4096, end - off))
                    if (n <= 0) break
                    off += n
                }
                if (e == epoch.get()) {
                    // let the tail of the buffer drain before releasing
                    val frames = info.dataSize / (2 * info.channels)
                    val deadline = System.currentTimeMillis() + 2000
                    while (t.playbackHeadPosition < frames && e == epoch.get() && System.currentTimeMillis() < deadline) Thread.sleep(20)
                }
                t.stop(); t.release()
            } catch (_: InterruptedException) {
                return
            } catch (_: Exception) {
            } finally {
                track = null
                playing = queue.isNotEmpty()
                outstanding.decrementAndGet()
            }
        }
    }
}

/** The web page's four sounds, plus one: high = listening, lower = sent (and mic
 *  closed), buzz = nothing heard or an error, long = question, two quick = the PC
 *  is reachable again. */
class Beeper(voiceCall: Boolean) {
    private val tone = ToneGenerator(if (voiceCall) AudioManager.STREAM_VOICE_CALL else AudioManager.STREAM_MUSIC, 70)

    fun beep(kind: Beep) {
        when (kind) {
            Beep.LISTEN -> tone.startTone(ToneGenerator.TONE_PROP_BEEP, 150)
            Beep.SENT -> tone.startTone(ToneGenerator.TONE_PROP_ACK, 150)
            Beep.FAIL -> tone.startTone(ToneGenerator.TONE_PROP_NACK, 250)
            Beep.QUESTION -> tone.startTone(ToneGenerator.TONE_PROP_PROMPT, 400)
            Beep.ONLINE -> tone.startTone(ToneGenerator.TONE_PROP_BEEP2, 300)
        }
    }

    fun close() = tone.release()
}

/**
 * "Call ended": two falling notes, played as media after a hang-up. By then
 * the headset's call link is gone, so a call-stream tone would go nowhere;
 * media plays in the headphones.
 */
fun playEndTone() {
    try {
        val t = ToneGenerator(AudioManager.STREAM_MUSIC, 70)
        t.startTone(ToneGenerator.TONE_PROP_ACK, 150)
        Thread.sleep(220)
        t.startTone(ToneGenerator.TONE_PROP_NACK, 200)
        Thread.sleep(260)
        t.release()
    } catch (_: Exception) {
    }
}
