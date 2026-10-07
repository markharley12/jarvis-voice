package app.jarvisvoice.core

/**
 * The room's background level: the quietest 100 ms frame of the last
 * [windowMs]. Speech always has gaps between words, so while you talk this
 * stays at the room's level; move somewhere noisier and it rises within
 * [windowMs].
 *
 * It replaces a running average that learned from every frame not counted as
 * speech. On a quiet mic (the phone's, un-gained) soft syllables sit only 2-3x
 * above the room, so they were learned as "background", which raised the bar,
 * which made more speech count as background: the estimate climbed from the
 * room's 0.0007 to 0.003-0.0065 while someone talked (24 Sep 2026), and messages
 * were cut off mid-sentence 3-4s in.
 *
 * [seed], when given, is a floor measured earlier (by the wake-word listener,
 * which has been hearing the room all along); it holds until the window fills.
 */
class NoiseFloor(private val seed: Double? = null, private val windowMs: Double = 3000.0) {
    private val levels = ArrayDeque<Pair<Double, Double>>()   // level, ms
    private var spanMs = 0.0

    var value: Double? = seed
        private set

    fun add(level: Double, ms: Double): Double {
        levels.addLast(level to ms)
        spanMs += ms
        while (levels.size > 1 && spanMs - levels.first().second >= windowMs) spanMs -= levels.removeFirst().second
        val quietest = levels.minOf { it.first }
        val v = if (seed != null && spanMs < windowMs) minOf(quietest, seed) else quietest
        value = v
        return v
    }
}
