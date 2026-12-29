package app.jarvisvoice.core

import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder

/** One line of the /api/turn stream. */
sealed class TurnEvent {
    data class Status(val text: String) : TurnEvent()
    data class Transcript(val text: String) : TurnEvent()
    data class Tool(val name: String, val detail: String) : TurnEvent()
    data class Say(val text: String, val audio: String) : TurnEvent()
    data class Confirm(val id: String, val question: String, val detail: String) : TurnEvent()
    data class Confirmed(val id: String, val verdict: String) : TurnEvent()
    data class Error(val message: String) : TurnEvent()
    /** [cost]: this turn's estimated cost (USD); [context]: tokens the chat now fills. Both null from older servers. */
    /** [chatChanged]: a voice command ("new chat", "switch to ...") changed the chat (v0.8). */
    data class Done(val cancelled: Boolean, val cost: Double? = null, val context: Long? = null,
                    val model: String? = null, val chatChanged: Boolean = false) : TurnEvent()
    object Ping : TurnEvent()
    data class Unknown(val raw: String) : TurnEvent()

    companion object {
        fun parse(line: String): TurnEvent {
            val j = JSONObject(line)
            return when (j.optString("type")) {
                "status" -> Status(j.optString("text"))
                "transcript" -> Transcript(j.optString("text"))
                "tool" -> Tool(j.optString("name"), j.optString("detail"))
                "say" -> Say(j.optString("text"), j.optString("audio"))
                "confirm" -> Confirm(j.optString("id"), j.optString("question"), j.optString("detail"))
                "confirmed" -> Confirmed(j.optString("id"), j.optString("verdict"))
                "error" -> Error(j.optString("message"))
                "done" -> Done(j.optBoolean("cancelled", false),
                    if (j.isNull("cost")) null else j.optDouble("cost").takeUnless { it.isNaN() },
                    if (j.isNull("context")) null else j.optLong("context").takeIf { it > 0 },
                    j.optString("model").takeIf { it.isNotBlank() && !j.isNull("model") },
                    j.optBoolean("chat_changed", false))
                "ping" -> Ping
                else -> Unknown(line)
            }
        }
    }
}

data class WakeResult(val hit: Boolean, val score: Double)

class HttpError(val code: Int, message: String) : Exception(message)

/** A choice the server offers (a model, an effort level or an approval level). */
data class Choice(val id: String, val label: String, val detail: String = "")

/**
 * Model, effort and approval level as the server holds them ("" = the desk's default, named in
 * [defaultModel]). [approval] is "" and [approvals] empty from a server older than approval levels.
 */
data class Settings(val model: String, val effort: String, val models: List<Choice>, val efforts: List<Choice>,
                    val defaultModel: String, val defaultEffort: String,
                    val approval: String = "", val approvals: List<Choice> = emptyList()) {
    fun modelLabel(): String = if (model.isEmpty()) "Default" + (if (defaultModel.isNotEmpty()) " ($defaultModel)" else "")
        else models.firstOrNull { it.id == model }?.label ?: model
    fun effortLabel(): String = if (effort.isEmpty()) "Default" + (if (defaultEffort.isNotEmpty()) " ($defaultEffort)" else "")
        else efforts.firstOrNull { it.id == effort }?.label ?: effort
    fun approvalLabel(): String = approvals.firstOrNull { it.id == approval }?.let { "${it.id}: ${it.label}" } ?: approval

    companion object {
        fun parse(j: JSONObject): Settings {
            fun choices(a: JSONArray?) = (0 until (a?.length() ?: 0)).map {
                val o = a!!.getJSONObject(it); Choice(o.optString("id"), o.optString("label"), o.optString("detail"))
            }
            return Settings(j.optString("model"), j.optString("effort"), choices(j.optJSONArray("models")),
                choices(j.optJSONArray("efforts")), j.optString("default_model"), j.optString("default_effort"),
                j.optString("approval"), choices(j.optJSONArray("approvals")))
        }
    }
}

/** A chat (a Claude Code session) in the history or the session browser. */
data class Chat(val id: String, val title: String, val first: String, val last: String, val turns: Int,
                val context: Long?, val current: Boolean, val voice: Boolean) {
    companion object {
        fun parse(o: JSONObject) = Chat(o.optString("id"), o.optString("title"), o.optString("first"),
            o.opt("last")?.toString()?.takeIf { it != "null" } ?: "",
            o.optInt("turns", o.optInt("prompts", 0)),
            if (o.isNull("context")) null else o.optLong("context").takeIf { it > 0 },
            o.optBoolean("current"), o.optBoolean("voice", true))
    }
}

data class Project(val key: String, val label: String, val sessions: Int, val resumable: Boolean)

/** One line of a past conversation: who is "you", "claude" or "tool". */
data class Line(val who: String, val text: String)

/**
 * The voice-agent server's HTTP API, as the web page uses it. [base] is the
 * page's URL, e.g. https://my-pc.tailnet.ts.net/voice or http://127.0.0.1:8767/voice.
 * Every request carries X-Voice-Agent: 1, which the server requires on POSTs
 * and on the history reads (it's what stops another web page on the phone
 * driving the agent or reading past conversations).
 *
 * Plain JVM (HttpURLConnection + org.json), so it runs in unit tests too.
 */
class Client(base: String) {
    val base: String = base.trimEnd('/')

    /** The server's state. A short [connectTimeout] makes a quick "is the PC there?" check. */
    fun state(connectTimeout: Int = 10_000): JSONObject =
        JSONObject(String(request("GET", "/api/state", null, null, 10_000, connectTimeout)))

    /** Score a chunk of sound. An empty chunk with reset=true warms the detector up. */
    fun wake(pcm: ShortArray, reset: Boolean): WakeResult {
        val j = JSONObject(String(request("POST", "/api/wake", toLittleEndian(pcm), mapOf(
            "Content-Type" to "audio/l16", "X-Wake-Reset" to if (reset) "1" else "0"), 15_000)))
        return WakeResult(j.optBoolean("hit"), j.optDouble("score", 0.0))
    }

    /** Send a recorded message and stream the reply events until the turn ends. */
    fun turn(wav: ByteArray, onEvent: (TurnEvent) -> Unit) = stream("/api/turn", wav, "audio/wav", onEvent)

    fun turnText(text: String, onEvent: (TurnEvent) -> Unit) =
        stream("/api/turn", JSONObject().put("text", text).toString().toByteArray(), "application/json", onEvent)

    /** Answer the waiting yes/no question with a recording. Returns the verdict: yes, no or other. */
    fun answer(confirmId: String, wav: ByteArray): JSONObject = JSONObject(String(request("POST", "/api/answer", wav,
        mapOf("Content-Type" to "audio/wav", "X-Confirm-Id" to confirmId), 60_000)))

    /** Answer it with typed words (judged like spoken ones), or a plain [decision] "yes"/"no" from a button. */
    fun answerText(confirmId: String, text: String? = null, decision: String? = null): JSONObject {
        val j = JSONObject().put("id", confirmId)
        if (text != null) j.put("text", text)
        if (decision != null) j.put("decision", decision)
        return postJson("/api/answer", j, 60_000)
    }

    fun stop() { request("POST", "/api/stop", ByteArray(0), null, 10_000) }

    // ---- v0.7: chats, settings, the session browser, usage (need a v0.7 server)

    /** Start a fresh chat; the old one stays in the history. */
    fun newChat(): JSONObject = postJson("/api/new", JSONObject(), 10_000)

    fun settings(): Settings = Settings.parse(state().getJSONObject("settings"))

    /** Change the model, effort ("" = Default) and/or approval level ("1" to "4"). Returns the settings now in force. */
    fun setSettings(model: String? = null, effort: String? = null, approval: String? = null): Settings {
        val j = JSONObject()
        if (model != null) j.put("model", model)
        if (effort != null) j.put("effort", effort)
        if (approval != null) j.put("approval", approval)
        return Settings.parse(postJson("/api/settings", j, 10_000))
    }

    /** The voice chats, newest first. */
    fun chats(): List<Chat> = getJson("/api/chats").optJSONArray("chats").let { a ->
        (0 until (a?.length() ?: 0)).map { Chat.parse(a!!.getJSONObject(it)) }
    }

    /** Make [id] the active chat. Returns its title and last few lines. */
    fun openChat(id: String): Pair<String, List<Line>> {
        val j = postJson("/api/chats/open", JSONObject().put("id", id), 10_000)
        return j.optString("title") to lines(j.optJSONArray("messages"))
    }

    fun renameChat(id: String, name: String) { postJson("/api/chats/rename", JSONObject().put("id", id).put("name", name), 10_000) }

    fun projects(): List<Project> = getJson("/api/projects").optJSONArray("projects").let { a ->
        (0 until (a?.length() ?: 0)).map {
            val o = a!!.getJSONObject(it)
            Project(o.optString("project"), o.optString("label"), o.optInt("sessions"), o.optBoolean("resumable"))
        }
    }

    fun sessions(project: String): List<Chat> = getJson("/api/sessions?project=" + enc(project)).optJSONArray("sessions").let { a ->
        (0 until (a?.length() ?: 0)).map { Chat.parse(a!!.getJSONObject(it)) }
    }

    /** A past conversation's lines, oldest first. */
    fun transcript(project: String, id: String): List<Line> =
        lines(getJson("/api/transcript?project=" + enc(project) + "&id=" + enc(id)).optJSONArray("messages"))

    fun usage(): JSONObject = getJson("/api/usage")

    /** Claude Code's own /usage (plan limits on a subscription), as text. Runs Claude Code, so it takes a few seconds. */
    fun planUsage(): String = getJson("/api/usage/plan", 100_000).optString("text")

    /** Claude Code's /compact on the active chat: summarised, so later messages re-read less. Can take a minute. */
    fun compact(): JSONObject = postJson("/api/chats/compact", JSONObject(), 330_000)

    // ---- v0.11: phone questions

    fun questions(): List<ServerQuestion> = getJson("/api/questions").optJSONArray("questions").let { a ->
        (0 until (a?.length() ?: 0)).map { ServerQuestion.parse(a!!.getJSONObject(it)) }
    }

    /** Hand over the reply to a question. Returning means it's saved on the PC; the same [replyId] can be sent again safely. */
    fun replyQuestion(id: String, round: Int, replyId: String, text: String, repliedAt: Long) {
        postJson("/api/questions/reply", JSONObject().put("id", id).put("round", round).put("reply_id", replyId)
            .put("text", text).put("replied_at", repliedAt), 15_000)
    }

    // ---- v0.12: the Waiting screen

    /** Features and saved notes, as the server words them: see [Waiting]. */
    fun waiting(): String = String(request("GET", "/api/waiting", null, null, 20_000, 5_000))

    /** Read the inbox now. Returns what was found, in words. Takes a few seconds, more with several new notes. */
    fun checkInbox(): String = postJson("/api/waiting/check", JSONObject(), 300_000).optString("message")

    /** Pause the inbox, or switch it back on (v0.14). */
    fun pauseInbox(on: Boolean) { postJson("/api/waiting/pause", JSONObject().put("paused", on), 20_000) }

    /** Diagnostics: one "client:" line in the server's journal. Never throws. */
    fun log(event: String, fields: Map<String, Any?> = emptyMap()) {
        try {
            val j = JSONObject().put("event", event).put("src", "app")
            for ((k, v) in fields) j.put(k, v)
            request("POST", "/api/log", j.toString().toByteArray(), mapOf("Content-Type" to "application/json"), 5_000)
        } catch (_: Exception) {
        }
    }

    /** Fetch a reply's audio; the server gives a path like /voice/audio/123.wav. */
    fun fetch(path: String): ByteArray {
        val url = URL(URL(base), path)
        val c = url.openConnection() as HttpURLConnection
        c.connectTimeout = 10_000; c.readTimeout = 30_000
        try {
            if (c.responseCode != 200) throw HttpError(c.responseCode, "GET $path: ${c.responseCode}")
            return c.inputStream.use { it.readBytes() }
        } finally { c.disconnect() }
    }

    private fun lines(a: JSONArray?): List<Line> = (0 until (a?.length() ?: 0)).map {
        val o = a!!.getJSONObject(it); Line(o.optString("who"), o.optString("text"))
    }

    private fun enc(s: String) = URLEncoder.encode(s, "UTF-8")

    private fun getJson(path: String, readTimeout: Int = 20_000): JSONObject =
        JSONObject(String(request("GET", path, null, null, readTimeout)))

    private fun postJson(path: String, body: JSONObject, timeout: Int): JSONObject =
        JSONObject(String(request("POST", path, body.toString().toByteArray(), mapOf("Content-Type" to "application/json"), timeout)))

    private fun stream(path: String, body: ByteArray, type: String, onEvent: (TurnEvent) -> Unit) {
        val c = open("POST", path, mapOf("Content-Type" to type), 330_000)   // server kills a turn at 300s
        try {
            c.doOutput = true
            c.setFixedLengthStreamingMode(body.size)
            c.outputStream.use { it.write(body) }
            if (c.responseCode != 200) throw HttpError(c.responseCode, errorText(c))
            BufferedReader(InputStreamReader(c.inputStream, Charsets.UTF_8)).use { r ->
                while (true) {
                    val line = r.readLine() ?: break
                    if (line.isBlank()) continue
                    onEvent(TurnEvent.parse(line))
                }
            }
        } finally { c.disconnect() }
    }

    private fun open(method: String, path: String, headers: Map<String, String>?, readTimeout: Int,
                     connectTimeout: Int = 10_000): HttpURLConnection {
        val c = URL(base + path).openConnection() as HttpURLConnection
        c.requestMethod = method
        c.connectTimeout = connectTimeout
        c.readTimeout = readTimeout
        c.setRequestProperty("X-Voice-Agent", "1")
        headers?.forEach { (k, v) -> c.setRequestProperty(k, v) }
        return c
    }

    private fun request(method: String, path: String, body: ByteArray?, headers: Map<String, String>?, readTimeout: Int,
                        connectTimeout: Int = 10_000): ByteArray {
        val c = open(method, path, headers, readTimeout, connectTimeout)
        try {
            if (body != null) {
                c.doOutput = true
                c.setFixedLengthStreamingMode(body.size)
                c.outputStream.use { it.write(body) }
            }
            val code = c.responseCode
            if (code !in 200..299) throw HttpError(code, errorText(c))
            return if (code == 204) ByteArray(0) else c.inputStream.use { it.readBytes() }
        } finally { c.disconnect() }
    }

    private fun errorText(c: HttpURLConnection): String {
        val msg = try { c.errorStream?.use { String(it.readBytes()) } } catch (_: Exception) { null }
        // The server's errors are {"error": "..."}: show just the words.
        val words = try { msg?.let { JSONObject(it).optString("error").takeIf { e -> e.isNotBlank() } } } catch (_: Exception) { null }
        return words ?: ("${c.requestMethod} ${c.url.path}: ${c.responseCode}" + (msg?.let { " $it" } ?: ""))
    }
}
