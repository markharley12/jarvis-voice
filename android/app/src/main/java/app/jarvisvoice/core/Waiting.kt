package app.jarvisvoice.core

import org.json.JSONArray
import org.json.JSONObject

/**
 * What the server's /api/waiting says: features to build and notes saved from
 * chats. The server writes the words, so a new stage there needs no new app;
 * [Item.state] only picks an icon. Phone questions are in [QuestionBook].
 */
data class Waiting(val features: List<Item>, val notes: List<Item>, val trouble: String?,
                   /** The inbox's pause switch (v0.14); null from a server that has none. */
                   val inbox: Inbox? = null) {
    data class Inbox(val paused: Boolean, val label: String)

    data class Item(val title: String, val state: String, val label: String, val project: String, val link: String?,
                    /** How far along a build is; 0 of 0 when that doesn't apply (v0.13). */
                    val step: Int = 0, val steps: Int = 0)

    companion object {
        /** "" is a phone that has never heard from the PC. Throws JSONException for anything else that isn't it. */
        fun parse(text: String): Waiting {
            if (text.isEmpty()) return Waiting(emptyList(), emptyList(), null)
            val o = JSONObject(text)
            return Waiting(items(o.getJSONArray("features")), items(o.getJSONArray("notes")), word(o, "trouble"),
                o.optJSONObject("inbox")?.let { Inbox(it.getBoolean("paused"), it.optString("label")) })
        }

        private fun items(a: JSONArray) = (0 until a.length()).map { a.getJSONObject(it) }.map {
            Item(it.optString("title"), it.optString("state"), it.optString("label"), it.optString("project"),
                // Opened with a tap, so only a web address will do.
                word(it, "link")?.takeIf { l -> l.startsWith("https://") || l.startsWith("http://") },
                it.optInt("step"), it.optInt("steps").coerceIn(0, 12))
        }

        private fun word(o: JSONObject, key: String): String? =
            if (o.isNull(key)) null else o.optString(key).takeIf { it.isNotBlank() }
    }
}
