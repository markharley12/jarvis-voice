package app.jarvisvoice.core

import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID

/** A phone question as the server lists it (never with its context). */
data class ServerQuestion(val id: String, val round: Int, val status: String, val question: String,
                          val askAt: Long, val message: String?) {
    companion object {
        fun parse(o: JSONObject) = ServerQuestion(o.optString("id"), o.optInt("round", 1), o.optString("status"),
            o.optString("question"), o.optLong("ask_at"), if (o.isNull("message")) null else o.optString("message"))
    }
}

/** What a question's notification should now say. */
sealed class Notice {
    abstract val id: String
    /** Ask it. */
    data class Ask(override val id: String, val question: String) : Notice()
    /** The reply is on the phone; the PC hasn't been reached yet. */
    data class Saved(override val id: String, val question: String, val reply: String) : Notice()
    /** The PC has the reply. [note] is set when it's waiting on something there. */
    data class Working(override val id: String, val question: String, val note: String?) : Notice()
    data class Finished(override val id: String, val question: String, val message: String, val ok: Boolean) : Notice()
    data class Remove(override val id: String) : Notice()
}

/**
 * The phone's own copy of the questions, which is what lets it ask on time and
 * take a reply with the PC off (most days it's only on in the evening). Plain
 * Kotlin: [load] and [save] keep one string, and callers show the [Notice]s it
 * returns. Not thread-safe: callers hold one lock.
 *
 * A reply is saved here before anything else happens, and stays until the
 * server says it's on the PC's disk.
 */
class QuestionBook(private val load: () -> String?, private val save: (String) -> Unit) {
    enum class Stage { SCHEDULED, SHOWN, UNSENT, SENT, SWIPED }

    data class Entry(val id: String, val round: Int, val question: String, val askAt: Long, val stage: Stage,
                     val nextAt: Long, val swipes: Int = 0, val reply: String = "", val replyId: String = "",
                     val repliedAt: Long = 0, val note: String? = null) {
        val answered get() = stage == Stage.UNSENT || stage == Stage.SENT
        fun needsAnswer(now: Long) = !answered && askAt <= now
    }

    private val entries = LinkedHashMap<String, Entry>()

    init {
        try {
            val a = JSONArray(load() ?: "[]")
            for (i in 0 until a.length()) a.getJSONObject(i).let { o ->
                val e = Entry(o.getString("id"), o.getInt("round"), o.getString("question"), o.getLong("askAt"),
                    Stage.valueOf(o.getString("stage")), o.getLong("nextAt"), o.optInt("swipes"), o.optString("reply"),
                    o.optString("replyId"), o.optLong("repliedAt"), if (o.isNull("note")) null else o.optString("note"))
                entries[e.id] = e
            }
        } catch (_: Exception) {
            entries.clear()                 // an unreadable copy: the next sync fetches it again
        }
    }

    private fun put(e: Entry) { entries[e.id] = e; store() }
    private fun drop(id: String) { entries.remove(id); store() }

    private fun store() {
        val a = JSONArray()
        for (e in entries.values) a.put(JSONObject().put("id", e.id).put("round", e.round).put("question", e.question)
            .put("askAt", e.askAt).put("stage", e.stage.name).put("nextAt", e.nextAt).put("swipes", e.swipes)
            .put("reply", e.reply).put("replyId", e.replyId).put("repliedAt", e.repliedAt).put("note", e.note ?: JSONObject.NULL))
        save(a.toString())
    }

    fun entry(id: String): Entry? = entries[id]

    /** Replies the PC doesn't have yet, oldest first. */
    fun unsent(): List<Entry> = entries.values.filter { it.stage == Stage.UNSENT }.sortedBy { it.repliedAt }

    fun awaiting(): Boolean = entries.values.any { it.stage == Stage.SENT }

    /** When the next question is due, for the alarm. */
    fun nextAt(): Long? = entries.values.filter { it.stage == Stage.SCHEDULED }.minOfOrNull { it.nextAt }

    /** Questions whose time has come. */
    fun due(now: Long): List<Notice> = entries.values.filter { it.stage == Stage.SCHEDULED && it.nextAt <= now }.map {
        put(it.copy(stage = Stage.SHOWN))
        Notice.Ask(it.id, it.question)
    }

    /** For the Waiting screen: every question the phone knows of, the ones that need an answer now first. */
    fun all(): List<Entry> = entries.values.sortedWith(compareBy({ it.answered }, { it.askAt }))

    /** How many need an answer now. One swiped away still does. */
    fun unanswered(now: Long): Int = entries.values.count { it.needsAnswer(now) }

    /** Every notification that should be up, for after a restart has cleared them. */
    fun current(): List<Notice> = entries.values.mapNotNull {
        when (it.stage) {
            Stage.SHOWN -> Notice.Ask(it.id, it.question)
            Stage.UNSENT -> Notice.Saved(it.id, it.question, it.reply)
            Stage.SENT -> Notice.Working(it.id, it.question, it.note)
            else -> null
        }
    }

    /** The person replied. Null if there's nothing to reply to, or no words in it. */
    fun reply(id: String, text: String, now: Long): Notice? {
        val e = entries[id] ?: return null
        if (e.stage == Stage.UNSENT || e.stage == Stage.SENT) return null
        if (text.isBlank()) return Notice.Ask(id, e.question)
        put(e.copy(stage = Stage.UNSENT, reply = text.trim(), replyId = UUID.randomUUID().toString(), repliedAt = now))
        return Notice.Saved(id, e.question, text.trim())
    }

    /** Swiped away unanswered: ask once more a day later, then leave them alone. */
    fun swiped(id: String, now: Long) {
        val e = entries[id] ?: return
        if (e.stage != Stage.SHOWN) return
        put(if (e.swipes == 0) e.copy(stage = Stage.SCHEDULED, nextAt = now + DAY, swipes = 1)
            else e.copy(stage = Stage.SWIPED, swipes = e.swipes + 1))
    }

    /** The server has the reply on disk. */
    fun sent(id: String): Notice? {
        val e = entries[id] ?: return null
        put(e.copy(stage = Stage.SENT, note = null))
        return Notice.Working(id, e.question, null)
    }

    /** The server won't take the reply (withdrawn, or answered elsewhere): show it back, so the words aren't lost. */
    fun rejected(id: String, why: String): Notice? {
        val e = entries[id] ?: return null
        drop(id)
        return Notice.Finished(id, e.question, "Not used: $why. You wrote: ${e.reply}", ok = false)
    }

    /**
     * Match the server's list. Unsent replies are never touched: they go to
     * [sent] or [rejected]. Call [due] afterwards for what should be asked now.
     */
    fun sync(server: List<ServerQuestion>): List<Notice> {
        val out = ArrayList<Notice>()
        val listed = server.associateBy { it.id }
        for (s in server) {
            val e = entries[s.id]
            if (e?.stage == Stage.UNSENT) continue
            if (s.status == "waiting") {
                when {
                    e == null || e.round != s.round || e.question != s.question || e.askAt != s.askAt -> {
                        // New, changed, or a follow-up. One moved to later comes off the screen.
                        put(Entry(s.id, s.round, s.question, s.askAt, Stage.SCHEDULED, s.askAt))
                        if (e != null && e.stage != Stage.SCHEDULED) out += Notice.Remove(s.id)
                    }
                    // The PC lost it after saying it had it (a restored file, say): send it again.
                    e.stage == Stage.SENT -> { put(e.copy(stage = Stage.UNSENT)); out += Notice.Saved(e.id, e.question, e.reply) }
                }
            } else if (e != null) {
                when {
                    s.status == "working" -> if (e.stage == Stage.SENT) {
                        if (e.note != s.message) { put(e.copy(note = s.message)); out += Notice.Working(e.id, e.question, s.message) }
                    } else { drop(s.id); out += Notice.Remove(s.id) }
                    e.stage == Stage.SENT && s.status != "cancelled" -> {
                        drop(s.id)
                        out += Notice.Finished(s.id, e.question, s.message ?: s.status, ok = s.status == "done")
                    }
                    else -> { drop(s.id); out += Notice.Remove(s.id) }      // withdrawn, or dealt with elsewhere
                }
            }
        }
        for (e in entries.values.toList()) if (e.id !in listed && e.stage != Stage.UNSENT) {
            drop(e.id); out += Notice.Remove(e.id)
        }
        return out
    }

    companion object {
        const val DAY = 86_400_000L

        /** Hand one reply to the PC. Null once it's saved there, or why it won't be. Throws if it should be tried again. */
        fun send(client: Client, e: Entry): String? = try {
            client.replyQuestion(e.id, e.round, e.replyId, e.reply, e.repliedAt)
            null
        } catch (x: HttpError) {
            // 409 withdrawn or answered, 400 unusable. Not 404: that's also a server too old for questions.
            if (x.code == 400 || x.code == 409) x.message ?: "refused" else throw x
        }
    }
}
