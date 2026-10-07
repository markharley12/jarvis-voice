package app.jarvisvoice.core

import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.max
import kotlin.math.sqrt

/** Everything here is 16 kHz mono signed 16-bit PCM, the server's native format. */
const val RATE = 16000

fun rms(frame: ShortArray, n: Int = frame.size): Double {
    if (n == 0) return 0.0
    var sum = 0.0
    for (i in 0 until n) {
        val v = frame[i] / 32768.0
        sum += v * v
    }
    return sqrt(sum / n)
}

fun msOf(samples: Int): Double = samples * 1000.0 / RATE

fun toLittleEndian(pcm: ShortArray): ByteArray {
    val buf = ByteBuffer.allocate(pcm.size * 2).order(ByteOrder.LITTLE_ENDIAN)
    for (s in pcm) buf.putShort(s)
    return buf.array()
}

/** A 16 kHz mono 16-bit WAV, the format /api/turn and /api/answer take. */
fun wav(pcm: ShortArray): ByteArray {
    val data = toLittleEndian(pcm)
    val b = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN)
    b.put("RIFF".toByteArray()); b.putInt(36 + data.size); b.put("WAVE".toByteArray())
    b.put("fmt ".toByteArray()); b.putInt(16); b.putShort(1); b.putShort(1)
    b.putInt(RATE); b.putInt(RATE * 2); b.putShort(2); b.putShort(16)
    b.put("data".toByteArray()); b.putInt(data.size)
    return ByteArrayOutputStream().apply { write(b.array()); write(data) }.toByteArray()
}

/** Where the samples are in a WAV from the server (piper: 22.05 kHz mono 16-bit). */
data class WavInfo(val sampleRate: Int, val channels: Int, val bits: Int, val dataOffset: Int, val dataSize: Int)

fun parseWav(bytes: ByteArray): WavInfo {
    require(bytes.size >= 12 && String(bytes, 0, 4) == "RIFF" && String(bytes, 8, 4) == "WAVE") { "not a WAV" }
    val b = ByteBuffer.wrap(bytes).order(ByteOrder.LITTLE_ENDIAN)
    var pos = 12
    var rate = 0; var channels = 0; var bits = 0
    while (pos + 8 <= bytes.size) {
        val id = String(bytes, pos, 4)
        val size = b.getInt(pos + 4)
        if (id == "fmt ") {
            channels = b.getShort(pos + 10).toInt()
            rate = b.getInt(pos + 12)
            bits = b.getShort(pos + 22).toInt()
        } else if (id == "data") {
            val usable = minOf(size, bytes.size - pos - 8)
            require(rate > 0) { "WAV data before fmt" }
            return WavInfo(rate, channels, bits, pos + 8, max(0, usable))
        }
        pos += 8 + size + (size and 1)
    }
    throw IllegalArgumentException("WAV has no data chunk")
}
