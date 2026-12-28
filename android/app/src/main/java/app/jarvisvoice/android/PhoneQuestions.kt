package app.jarvisvoice.android

import android.app.AlarmManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.RemoteInput
import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import app.jarvisvoice.core.Client
import app.jarvisvoice.core.Notice
import app.jarvisvoice.core.QuestionBook

/**
 * Phone questions (v0.11): Claude on the PC saves a question, and it shows
 * here as a notification at its time, with a reply box.
 *
 * The PC is often off, so nothing here waits on it. A job fetches the
 * schedule about every 15 minutes when the PC can be reached; an alarm on the
 * phone asks each question on time; a reply is kept on the phone until the PC
 * has it. Nothing goes through a push service. The rules are in
 * [QuestionBook]; this is only the Android side.
 */
object PhoneQuestions {
    private const val ASK = "questions"
    private const val RESULTS = "question-results"
    private const val JOB_PERIODIC = 20
    private const val JOB_NOW = 21
    const val ACTION_DUE = "app.jarvisvoice.QUESTION_DUE"
    const val ACTION_REPLY = "app.jarvisvoice.QUESTION_REPLY"
    const val ACTION_SWIPED = "app.jarvisvoice.QUESTION_SWIPED"
    const val EXTRA_ID = "question_id"
    private const val KEY_TEXT = "reply"

    /** One change to the book at a time; held during network calls only by [exchange]. */
    private val lock = Any()
    private val network = Any()

    private fun book(ctx: Context): QuestionBook {
        // commit, not apply: a reply must be on disk before the notification says so.
        val p = ctx.getSharedPreferences("questions", Context.MODE_PRIVATE)
        return QuestionBook({ p.getString("book", null) }, { p.edit().putString("book", it).commit() })
    }

    /** Do something to the book, show what it says, and set the alarm for the next question. */
    private fun <T> change(ctx: Context, fn: (QuestionBook) -> T): T = synchronized(lock) {
        val b = book(ctx)
        val r = fn(b)
        b.due(System.currentTimeMillis()).forEach { show(ctx, it) }
        setAlarm(ctx, b.nextAt())
        Bus.waiting()
        r
    }

    /** The phone's own copy, for the Waiting screen: there with the PC off. */
    fun all(ctx: Context): List<QuestionBook.Entry> = synchronized(lock) { book(ctx).all() }
    fun unanswered(ctx: Context): Int = synchronized(lock) { book(ctx).unanswered(System.currentTimeMillis()) }

    /** The app opened, the phone started, or the app was updated: put everything back in place. */
    fun start(ctx: Context, repost: Boolean = false) {
        change(ctx) { b -> if (repost) b.current().forEach { show(ctx, it, quiet = true) } }
        if (!Prefs(ctx).url.startsWith("http")) return
        val jobs = ctx.getSystemService(JobScheduler::class.java)
        if (jobs.getPendingJob(JOB_PERIODIC) == null)
            jobs.schedule(JobInfo.Builder(JOB_PERIODIC, ComponentName(ctx, QuestionJob::class.java))
                .setPeriodic(15 * 60_000L)
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPersisted(true)
                .build())
        syncNow(ctx)
    }

    fun syncNow(ctx: Context) {
        val b = JobInfo.Builder(JOB_NOW, ComponentName(ctx, QuestionJob::class.java))
            .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
        if (Build.VERSION.SDK_INT >= 31) b.setExpedited(true)
        val jobs = ctx.getSystemService(JobScheduler::class.java)
        // Expedited jobs have a daily allowance; without it, an ordinary job.
        if (jobs.schedule(b.build()) != JobScheduler.RESULT_SUCCESS && Build.VERSION.SDK_INT >= 31)
            jobs.schedule(b.setExpedited(false).build())
    }

    fun due(ctx: Context) = change(ctx) { }

    fun reply(ctx: Context, id: String, text: String) {
        change(ctx) { b -> b.reply(id, text, System.currentTimeMillis())?.let { show(ctx, it) } }
        syncNow(ctx)
    }

    fun swiped(ctx: Context, id: String) = change(ctx) { it.swiped(id, System.currentTimeMillis()) }

    fun question(ctx: Context, id: String): String? = synchronized(lock) {
        book(ctx).entry(id)?.takeIf { it.stage != QuestionBook.Stage.UNSENT && it.stage != QuestionBook.Stage.SENT }?.question
    }

    /** Talk to the PC. True if a reply is there and being dealt with. Throws if it can't be reached. */
    fun exchange(ctx: Context): Boolean {
        val url = Prefs(ctx).url
        if (!url.startsWith("http")) return false
        val client = Client(url)
        synchronized(network) {
            // Requests are made without the book's lock, so replying never waits for the PC.
            val replies = synchronized(lock) { book(ctx).unsent() }
            for (e in replies) {
                val refused = QuestionBook.send(client, e)
                change(ctx) { b -> (if (refused == null) b.sent(e.id) else b.rejected(e.id, refused))?.let { show(ctx, it) } }
            }
            val list = client.questions()
            return change(ctx) { b -> b.sync(list).forEach { show(ctx, it) }; b.awaiting() }
        }
    }

    // ---- alarm

    private fun setAlarm(ctx: Context, at: Long?) {
        val am = ctx.getSystemService(AlarmManager::class.java)
        val pi = PendingIntent.getBroadcast(ctx, 0, Intent(ctx, QuestionReceiver::class.java).setAction(ACTION_DUE),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        if (at == null) { am.cancel(pi); return }
        if (Build.VERSION.SDK_INT < 31 || am.canScheduleExactAlarms())
            am.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, at, pi)
        else am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, at, pi)
    }

    // ---- notifications

    private fun show(ctx: Context, n: Notice, quiet: Boolean = false) {
        val nm = ctx.getSystemService(NotificationManager::class.java)
        if (n is Notice.Remove) { nm.cancel(n.id, 1); return }
        if (nm.getNotificationChannel(ASK) == null)
            nm.createNotificationChannel(NotificationChannel(ASK, "Questions", NotificationManager.IMPORTANCE_DEFAULT))
        if (nm.getNotificationChannel(RESULTS) == null)
            nm.createNotificationChannel(NotificationChannel(RESULTS, "Question results", NotificationManager.IMPORTANCE_LOW))
        val loud = n is Notice.Ask || (n is Notice.Finished && !n.ok)
        val (title, text) = when (n) {
            is Notice.Ask -> "Jarvis has a question" to n.question
            is Notice.Saved -> "Reply saved on this phone" to "“${n.reply}”\nIt goes to your PC when it can be reached."
            is Notice.Working -> (if (n.note == null) "Updating your notes…" else "Your reply is waiting") to (n.note ?: n.question)
            is Notice.Finished -> (if (n.ok) "Done" else "Needs a look") to n.message
            is Notice.Remove -> return
        }
        val open = PendingIntent.getActivity(ctx, n.id.hashCode(), Intent(ctx, MainActivity::class.java)
            .setData(uri(n.id)).putExtra(EXTRA_ID, n.id).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val b = Notification.Builder(ctx, if (loud) ASK else RESULTS)
            .setSmallIcon(android.R.drawable.ic_menu_help)
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setContentIntent(open)
            .setOnlyAlertOnce(quiet)
            .setAutoCancel(n is Notice.Finished)
            // With the phone set to hide sensitive notifications, the lock screen shows only this.
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .setPublicVersion(Notification.Builder(ctx, if (loud) ASK else RESULTS)
                .setSmallIcon(android.R.drawable.ic_menu_help)
                .setContentTitle(if (n is Notice.Ask) "Jarvis has a question" else "Jarvis").build())
        if (n is Notice.Ask) {
            b.setDeleteIntent(PendingIntent.getBroadcast(ctx, 0, intent(ctx, ACTION_SWIPED, n.id), PendingIntent.FLAG_IMMUTABLE))
            // Mutable: Android adds the typed words to it. It names our own receiver, so nothing else can catch it.
            val send = PendingIntent.getBroadcast(ctx, 0, intent(ctx, ACTION_REPLY, n.id),
                PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0))
            val action = Notification.Action.Builder(null, "Reply", send)
                .addRemoteInput(RemoteInput.Builder(KEY_TEXT).setLabel("Your answer").build())
                .setAllowGeneratedReplies(false)
            if (Build.VERSION.SDK_INT >= 31) action.setAuthenticationRequired(true)      // unlock first
            b.addAction(action.build())
        }
        nm.notify(n.id, 1, b.build())
    }

    /** The id is in the data too: extras alone don't make two PendingIntents different. */
    private fun intent(ctx: Context, action: String, id: String) =
        Intent(ctx, QuestionReceiver::class.java).setAction(action).setData(uri(id)).putExtra(EXTRA_ID, id)

    private fun uri(id: String) = Uri.fromParts("jarvis-question", id, null)

    fun typed(intent: Intent): String =
        RemoteInput.getResultsFromIntent(intent)?.getCharSequence(KEY_TEXT)?.toString() ?: ""
}

/** Alarms, replies, swipes, and the phone starting up. */
class QuestionReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        val id = intent.getStringExtra(PhoneQuestions.EXTRA_ID) ?: ""
        when (intent.action) {
            PhoneQuestions.ACTION_DUE -> PhoneQuestions.due(ctx)
            PhoneQuestions.ACTION_REPLY -> PhoneQuestions.reply(ctx, id, PhoneQuestions.typed(intent))
            PhoneQuestions.ACTION_SWIPED -> PhoneQuestions.swiped(ctx, id)
            // A restart or an update clears alarms and notifications.
            Intent.ACTION_BOOT_COMPLETED, Intent.ACTION_MY_PACKAGE_REPLACED -> PhoneQuestions.start(ctx, repost = true)
            // The clock moved: the alarm was set against the old one.
            Intent.ACTION_TIME_CHANGED -> PhoneQuestions.due(ctx)
        }
    }
}

/** One exchange with the PC, then a few minutes' wait for the outcome if a reply is being dealt with. */
class QuestionJob : JobService() {
    @Volatile private var stopped = false

    override fun onStartJob(params: JobParameters): Boolean {
        stopped = false
        Thread({
            try {
                val until = System.currentTimeMillis() + 5 * 60_000
                while (PhoneQuestions.exchange(applicationContext) && !stopped && System.currentTimeMillis() < until)
                    Thread.sleep(4_000)
            } catch (_: Exception) {
                // The PC is off or out of reach, as it often is. The periodic job tries again.
            }
            if (!stopped) jobFinished(params, false)
        }, "jarvis-questions").start()
        return true
    }

    override fun onStopJob(params: JobParameters): Boolean { stopped = true; return false }
}
