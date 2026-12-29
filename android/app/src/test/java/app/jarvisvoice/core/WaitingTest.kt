package app.jarvisvoice.core

import org.json.JSONException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

/** The Waiting screen's two sources: the PC's list, and the phone's own questions. */
class WaitingTest {
    @Test fun `the server's list is read, and only web links are kept`() {
        val w = Waiting.parse("""{"trouble": null, "notes": [{"title": "Sums", "state": "sent", "label": "With it"}],
            "features": [{"title": "Dark", "state": "ready", "label": "Ready to try", "project": "My App", "link": "https://pc:8444/"},
                         {"title": "Odd", "state": "brand-new-stage", "label": "Hm", "link": "intent://x"}]}""")
        assertEquals("https://pc:8444/", w.features[0].link)
        assertNull(w.features[1].link)
        assertEquals("With it", w.notes.single().label)
        assertNull(w.trouble)
        assertEquals("a server that says nothing about steps", 0, w.features[0].steps)
        val b = Waiting.parse("""{"notes": [], "features": [{"title": "Dark", "state": "building", "step": 2, "steps": 4}]}""")
        assertEquals(2 to 4, b.features.single().let { it.step to it.steps })
    }

    @Test fun `the inbox switch is read, and an older server has none`() {
        fun inbox(more: String) = Waiting.parse("""{"notes": [], "features": []$more}""").inbox
        assertEquals(Waiting.Inbox(true, "Paused"), inbox(""", "inbox": {"paused": true, "label": "Paused"}"""))
        assertEquals(false, inbox(""", "inbox": {"paused": false, "label": "On"}""")!!.paused)
        assertNull(inbox(""))
    }

    @Test fun `nothing yet is empty, and rubbish is an error`() {
        assertTrue(Waiting.parse("").features.isEmpty())
        for (bad in listOf("<html>", "{}")) assertThrows(JSONException::class.java) { Waiting.parse(bad) }
    }

    @Test fun `questions that need an answer now are counted, swiped ones too`() {
        var disk: String? = null
        val b = QuestionBook({ disk }, { disk = it })
        fun q(id: String, at: Long) = ServerQuestion(id, 1, "waiting", "$id?", at, null)
        b.sync(listOf(q("a", 1_000), q("b", 1_000), q("c", 1_000), q("later", 9_000)))
        b.due(2_000)
        b.swiped("b", 2_000)
        b.reply("c", "yes", 2_000)
        assertEquals(2, b.unanswered(2_000))
        assertEquals(listOf("a", "b", "later", "c"), b.all().map { it.id })
        assertEquals("one swiped away can still be answered", "yes", b.reply("b", "yes", 3_000).let { b.entry("b")!!.reply })
    }
}
