package app.jarvisvoice.core

import app.jarvisvoice.core.QuestionBook.Stage
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

/** Phone questions on the phone's side: what is asked when, and that a reply is never lost with the PC off. */
class QuestionBookTest {
    private var disk: String? = null
    private fun book() = QuestionBook({ disk }, { disk = it })          // each call: the app starting again
    private fun q(status: String = "waiting", round: Int = 1, at: Long = 1_000, text: String = "Has it come?", msg: String? = null) =
        listOf(ServerQuestion("q-1", round, status, text, at, msg))

    @Test fun `asked at its time, with no PC and after a restart`() {
        assertTrue(book().sync(q()).isEmpty())
        assertEquals(1_000L, book().nextAt())
        assertTrue(book().due(999).isEmpty())
        assertEquals(listOf(Notice.Ask("q-1", "Has it come?")), book().due(1_000))
        assertTrue("asked once", book().due(2_000).isEmpty())
        assertEquals("put back after a restart", listOf(Notice.Ask("q-1", "Has it come?")), book().current())
    }

    @Test fun `a reply is kept with its time until the PC has it`() {
        book().apply { sync(q()); due(1_000) }
        assertTrue(book().reply("q-1", " yes ", 5_000) is Notice.Saved)
        val e = book().unsent().single()
        assertEquals("yes", e.reply); assertEquals(5_000L, e.repliedAt)
        assertTrue("a sync can't disturb it", book().sync(q()).isEmpty() && book().sync(emptyList()).isEmpty())
        assertEquals("the same id every time it's sent", e.replyId, book().unsent().single().replyId)
        assertTrue(book().sent("q-1") is Notice.Working)
        assertTrue(book().awaiting() && book().unsent().isEmpty())
        assertNull("one reply only", book().reply("q-1", "again", 6_000))
        assertEquals(listOf(Notice.Finished("q-1", "Has it come?", "Noted.", true)), book().sync(q("done", msg = "Noted.")))
        assertNull(book().entry("q-1"))
        assertTrue("old finished ones don't come back", book().sync(q("done", msg = "Noted.")).isEmpty())
    }

    @Test fun `an empty reply asks again rather than sending nothing`() {
        book().apply { sync(q()); due(1_000) }
        assertTrue(book().reply("q-1", "  ", 5_000) is Notice.Ask)
        assertTrue(book().unsent().isEmpty())
    }

    @Test fun `a refused reply is shown back`() {
        book().apply { sync(q()); due(1_000); reply("q-1", "81,000 miles", 5_000) }
        val n = book().rejected("q-1", "that question was withdrawn") as Notice.Finished
        assertTrue(n.message, !n.ok && "81,000 miles" in n.message && "withdrawn" in n.message)
    }

    @Test fun `a follow-up is asked straight away`() {
        book().apply { sync(q()); due(1_000); reply("q-1", "yes", 5_000); sent("q-1") }
        book().sync(q(round = 2, at = 6_000, text = "And the mileage?"))
        assertEquals(listOf(Notice.Ask("q-1", "And the mileage?")), book().due(6_000))
        assertNotNull(book().reply("q-1", "81,000", 7_000))
        assertEquals(2, book().unsent().single().round)
    }

    @Test fun `trouble on the PC is passed on`() {
        book().apply { sync(q()); due(1_000); reply("q-1", "yes", 5_000); sent("q-1") }
        assertEquals(listOf(Notice.Working("q-1", "Has it come?", "needs signing in")), book().sync(q("working", msg = "needs signing in")))
        assertTrue("said once", book().sync(q("working", msg = "needs signing in")).isEmpty())
        assertEquals(false, (book().sync(q("failed", msg = "Couldn't")).single() as Notice.Finished).ok)
    }

    @Test fun `swiped away, it comes back once, a day later`() {
        book().apply { sync(q()); due(1_000); swiped("q-1", 2_000) }
        assertTrue(book().sync(q()).isEmpty())
        assertEquals(2_000 + QuestionBook.DAY, book().nextAt())
        assertEquals(1, book().due(2_000 + QuestionBook.DAY).size)
        book().swiped("q-1", 3_000 + QuestionBook.DAY)
        assertNull(book().nextAt())
        book().sync(q())
        assertEquals(Stage.SWIPED, book().entry("q-1")!!.stage)
    }

    @Test fun `moved, withdrawn or dealt with elsewhere`() {
        book().apply { sync(q()); due(1_000) }
        assertEquals(listOf(Notice.Remove("q-1")), book().sync(q(at = 9_000)))
        assertEquals(9_000L, book().nextAt())
        assertEquals(listOf(Notice.Remove("q-1")), book().sync(q("cancelled", at = 9_000)))
        assertNull(book().nextAt())
    }

    @Test fun `a damaged copy starts empty rather than crashing`() {
        disk = "[{oops"
        assertTrue(book().current().isEmpty())
    }

    @Test fun `sending says saved, refused or try later`() {
        var code = 200
        var got: JSONObject? = null
        val http = MiniHttp { req, res ->
            assertEquals("1", req.header("X-Voice-Agent"))
            got = JSONObject(String(req.body))
            res.send(code, """{"error": "that question was withdrawn"}""")
        }
        val client = Client("http://127.0.0.1:${http.port}/voice")
        val e = QuestionBook.Entry("q-1", 2, "Q?", 1_000, Stage.UNSENT, 1_000, reply = "yes", replyId = "r1", repliedAt = 5_000)
        assertNull(QuestionBook.send(client, e))
        val sent = got!!
        assertEquals(listOf("q-1", 2, "r1", "yes", 5_000L), listOf("id", "round", "reply_id", "text").map { sent.get(it) } + sent.getLong("replied_at"))
        code = 409
        assertEquals("that question was withdrawn", QuestionBook.send(client, e))
        for (c in listOf(404, 500, 502)) { code = c; assertThrows(HttpError::class.java) { QuestionBook.send(client, e) } }
    }
}
