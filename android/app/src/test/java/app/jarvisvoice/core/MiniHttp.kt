package app.jarvisvoice.core

import java.io.BufferedInputStream
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import kotlin.concurrent.thread

/**
 * A tiny HTTP/1.1 server for tests. Android unit tests compile against the
 * Android API, which leaves out com.sun.net.httpserver, so this stands in.
 * One request per connection; responses end by closing the connection, which
 * also makes streamed (NDJSON) replies simple.
 */
class MiniHttp(private val handler: (Request, Response) -> Unit) {
    /** Throw from a handler to hang up without replying (the client sees a network error). */
    class Drop : Exception()

    class Request(val method: String, val path: String, val headers: Map<String, String>, val body: ByteArray) {
        fun header(name: String) = headers[name.lowercase()]
    }

    class Response(private val out: OutputStream) {
        private var started = false
        fun start(code: Int, type: String = "application/json", length: Long? = null) {
            started = true
            val sb = StringBuilder("HTTP/1.1 $code X\r\nContent-Type: $type\r\nConnection: close\r\n")
            if (length != null) sb.append("Content-Length: $length\r\n")
            sb.append("\r\n")
            out.write(sb.toString().toByteArray()); out.flush()
        }
        fun write(b: ByteArray) { out.write(b); out.flush() }
        fun send(code: Int, body: ByteArray, type: String = "application/json") { start(code, type, body.size.toLong()); write(body) }
        fun send(code: Int, body: String) = send(code, body.toByteArray())
        val isStarted get() = started
    }

    private val server = ServerSocket(0, 50, InetAddress.getByName("127.0.0.1"))
    val port: Int = server.localPort
    @Volatile private var running = true

    init {
        thread(isDaemon = true, name = "minihttp") {
            while (running) {
                val s = try { server.accept() } catch (_: Exception) { break }
                thread(isDaemon = true) { serve(s) }
            }
        }
    }

    private fun serve(s: Socket) = s.use {
        val input = BufferedInputStream(s.getInputStream())
        val lines = generateSequence { readLine(input) }.takeWhile { it.isNotEmpty() }.toList()
        if (lines.isEmpty()) return
        val (method, path) = lines[0].split(" ").let { it[0] to it[1] }
        val headers = lines.drop(1).mapNotNull { l -> l.indexOf(':').takeIf { it > 0 }?.let { l.substring(0, it).trim().lowercase() to l.substring(it + 1).trim() } }.toMap()
        val len = headers["content-length"]?.toIntOrNull() ?: 0
        val body = ByteArray(len)
        var got = 0
        while (got < len) { val n = input.read(body, got, len - got); if (n < 0) break; got += n }
        val res = Response(s.getOutputStream())
        try { handler(Request(method, path.substringBefore('?'), headers, body), res) }
        catch (_: Drop) { /* no reply at all: the socket just closes, like a dead connection */ }
        catch (e: Exception) { if (!res.isStarted) res.send(500, """{"error": "${e.javaClass.simpleName}"}""") }
    }

    private fun readLine(input: InputStream): String? {
        val sb = StringBuilder()
        while (true) {
            val c = input.read()
            if (c < 0) return if (sb.isEmpty()) null else sb.toString()
            if (c == '\n'.code) return sb.toString().trimEnd('\r')
            sb.append(c.toChar())
        }
    }

    fun close() { running = false; server.close() }
}
