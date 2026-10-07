package app.jarvisvoice.core

import kotlin.math.max

/** A stretch of sound to send to the wake-word detector. [reset] starts a new stretch. */
class WakeChunk(val pcm: ShortArray, val reset: Boolean)

/**
 * Decides which sound goes to the wake-word detector on the PC. Only sound
 * above the room's noise floor is sent, with [prerollMs] from before it (so
 * the start of "Hey Jarvis" isn't lost) and until [hangMs] of quiet, in
 * chunks of about [sendMs]. Silence costs no data.
 *
 * Ported from the web page's wakeOn(). The page measured ~1 MB for a
 * 3-minute session this way (24 Sep 2026).
 */
class WakeGate(
    private val prerollMs: Double = 1500.0,
    private val hangMs: Double = 1200.0,
    private val sendMs: Double = 500.0,
    private val minLevel: Double = MIN_SPEECH,   // was 0.01, the web page's; see Endpointer
) {
    /** The room's noise floor (quietest moment of the last 3s). Seeds [Endpointer]. */
    private val noise = NoiseFloor()
    val floor: Double? get() = noise.value
    private val pre = ArrayDeque<ShortArray>()
    private var preMs = 0.0
    private val out = ArrayList<ShortArray>()
    private var outMs = 0.0
    private var active = false
    private var quietMs = 0.0
    private var needReset = true

    /** Feed one frame. Returns the chunks (0 or 1) now ready to send. */
    fun feed(frame: ShortArray, level: Double = rms(frame)): List<WakeChunk> {
        val ms = msOf(frame.size)
        val f = noise.add(level, ms)
        val loud = level > max(minLevel, f * 3)
        if (!active) {
            pre.addLast(frame); preMs += ms
            while (preMs - msOf(pre.first().size) > prerollMs) preMs -= msOf(pre.removeFirst().size)
            if (!loud) return emptyList()
            active = true; quietMs = 0.0; needReset = true
            out.addAll(pre); outMs = preMs
            pre.clear(); preMs = 0.0
        } else {
            out.add(frame); outMs += ms
            quietMs = if (loud) 0.0 else quietMs + ms
            if (quietMs >= hangMs) {
                active = false
                return flush()
            }
        }
        return if (outMs >= sendMs) flush() else emptyList()
    }

    /** Forget any sound in progress (a message is being recorded, or a hit just landed). */
    fun clear() {
        pre.clear(); preMs = 0.0; out.clear(); outMs = 0.0; active = false; needReset = true
    }

    /** The next chunk must restart the detector's context (a chunk was dropped). */
    fun markReset() { needReset = true }

    private fun flush(): List<WakeChunk> {
        if (out.isEmpty()) return emptyList()
        val n = out.sumOf { it.size }
        val pcm = ShortArray(n)
        var o = 0
        for (c in out) { c.copyInto(pcm, o); o += c.size }
        out.clear(); outMs = 0.0
        val chunk = WakeChunk(pcm, needReset)
        needReset = false
        return listOf(chunk)
    }
}
