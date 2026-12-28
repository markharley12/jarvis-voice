package app.jarvisvoice.android

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import app.jarvisvoice.core.Beep
import app.jarvisvoice.core.Client
import app.jarvisvoice.core.Io
import app.jarvisvoice.core.RATE
import app.jarvisvoice.core.Session
import app.jarvisvoice.core.SileroVad

/**
 * Holds the mic while Jarvis is on, with the screen off too. That's the whole
 * reason this app exists: Android gives a background web page silent audio
 * 10-20s after it leaves the screen, but a foreground service of type
 * "microphone" may keep listening, with a notification saying so.
 *
 * The mic loop reads 100 ms frames and hands each to [Session], which does
 * everything else.
 *
 * With the headset's mic (v0.7), Jarvis is a phone call ([JarvisCall]) so the
 * end-call button hangs it up. Setting that up takes a moment, so it runs on
 * its own thread before the mic starts. If the call can't be placed, or it
 * doesn't bring the headset's audio up, the v0.6 route is used instead, and
 * the headset link dropping (which is what a hang-up press does to it) ends
 * Jarvis as a hang-up would.
 */
class JarvisService : Service() {
    @Volatile private var session: Session? = null
    private var player: Player? = null
    private var beeper: Beeper? = null
    private var micThread: Thread? = null
    @Volatile private var running = false
    private var wakeLock: PowerManager.WakeLock? = null
    @Volatile private var usedHeadset = false
    @Volatile private var routedV06 = false
    @Volatile private var micWatch = true
    private var vad: SileroVad? = null
    private var scoWatch: BroadcastReceiver? = null
    private val main = Handler(Looper.getMainLooper())

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> { stopEverything(); stopSelf(); return START_NOT_STICKY }
            ACTION_TALK -> { session?.talk(); return START_NOT_STICKY }
            ACTION_TEXT -> { session?.sendText(intent.getStringExtra(EXTRA_TEXT) ?: ""); return START_NOT_STICKY }
            ACTION_ANSWER -> { session?.answer(intent.getBooleanExtra(EXTRA_YES, false)); return START_NOT_STICKY }
            ACTION_SETTINGS -> { session?.autoListenMs = Prefs(this).autoListenMs; return START_NOT_STICKY }
        }
        if (running) return START_NOT_STICKY
        val prefs = Prefs(this)
        startForeground(NOTIFY_ID, notification("Starting…"), ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE)
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            Bus.status("Microphone permission needed")
            stopSelf(); return START_NOT_STICKY
        }
        running = true
        Bus.running(true)
        Handler(Looper.getMainLooper()).post { FloatingBubble.attach(this) }
        Bus.status("Starting…")
        wakeLock = (getSystemService(Context.POWER_SERVICE) as PowerManager)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "jarvis:listening").apply { acquire() }
        Thread({ setUp(prefs) }, "jarvis-setup").start()
        return START_NOT_STICKY
    }

    /** Audio route, player, speech detector, session, mic: off the main thread (the call takes a moment). */
    private fun setUp(prefs: Prefs) {
        val client = Client(prefs.url)
        val notes = LinkedHashMap<String, Any?>()
        usedHeadset = prefs.headsetMic && routeAudio(prefs, client, notes)
        if (!running) { tearDownRoute(); return }       // stopped while the call was being placed
        val p = Player(voiceCall = usedHeadset).also { player = it }
        val b = Beeper(voiceCall = usedHeadset).also { beeper = it }
        // The speech detector for the end of a message. If it won't load, the
        // loudness rule takes over: worse in a car, fine indoors.
        val vadError = try { vad = SileroVad(assets.open("silero_vad.onnx").use { it.readBytes() }); null }
            catch (e: Throwable) { e.toString() }
        val s = Session(client, speech = vad, autoListenMs = prefs.autoListenMs, io = object : Io {
            override fun beep(kind: Beep) = b.beep(kind)
            override fun play(wav: ByteArray) = p.play(wav)
            override fun silence() = p.silence()
            override fun playing() = p.busy()
            override fun status(text: String) { Bus.status(text); updateNotification(text) }
            override fun line(who: String, text: String) = Bus.line(who, text)
            override fun question(question: String?) = Bus.question(question)
            override fun info(text: String) = Bus.info(text)
        })
        session = s
        if (!running) {                                  // stopped while this was starting up
            s.close(); session = null
            p.close(); b.close(); vad?.close(); vad = null
            return
        }
        s.start()
        JarvisCall.onRoute = { change -> s.log("call-route", mapOf("change" to change)) }
        s.log("app-mic", mapOf("headset" to usedHeadset, "sdk" to Build.VERSION.SDK_INT, "model" to Build.MODEL,
            "vad" to (vad != null), "vadError" to (vadError ?: ""), "version" to VERSION) + notes)
        micWatch = prefs.micWatch
        micThread = Thread({ micLoop(s) }, "jarvis-mic").apply { start() }
    }

    /**
     * The headset's mic: as a phone call if allowed and it works, else the
     * v0.6 way. Returns whether the headset carries the audio. [notes] gets
     * what happened, for the journal.
     */
    private fun routeAudio(prefs: Prefs, client: Client, notes: MutableMap<String, Any?>): Boolean {
        val headset = headsetAvailable()
        notes["headsetFound"] = headset
        if (prefs.callMode && (headset || prefs.callTest)) {
            JarvisCall.onHangUp = { why -> main.post { hangUp(why) } }
            val why = JarvisCall.start(this)
            notes["call"] = why ?: "active"
            if (why == null) {
                if (!headset) return false               // the emulator test: a call, no headset
                if (waitForBluetooth(4_000)) { notes["callRoute"] = JarvisCall.route; return true }
                JarvisCall.requestBluetooth()
                if (waitForBluetooth(3_000)) { notes["callRoute"] = JarvisCall.route + " (asked)"; return true }
                notes["callRoute"] = JarvisCall.route + ": no headset, so v0.6 route"
                JarvisCall.end()
                Thread.sleep(500)                         // let Telecom leave call mode first
            }
        }
        if (!headset) return false
        routedV06 = routeToHeadset()
        notes["route"] = if (routedV06) "v0.6" else "failed"
        if (routedV06) watchHeadsetLink()
        return routedV06
    }

    private fun headsetAvailable(): Boolean {
        val am = getSystemService(Context.AUDIO_SERVICE) as AudioManager
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) return false
            return am.availableCommunicationDevices.any {
                it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || it.type == AudioDeviceInfo.TYPE_BLE_HEADSET
            }
        }
        @Suppress("DEPRECATION")
        return am.isBluetoothScoAvailableOffCall
    }

    /** Is the call's audio on the headset yet? Telecom's word for it, or the audio system's. */
    private fun waitForBluetooth(ms: Long): Boolean {
        val am = getSystemService(Context.AUDIO_SERVICE) as AudioManager
        val until = System.currentTimeMillis() + ms
        while (System.currentTimeMillis() < until && running) {
            if (JarvisCall.route == "bluetooth") return true
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                val t = am.communicationDevice?.type
                if (t == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || t == AudioDeviceInfo.TYPE_BLE_HEADSET) return true
            }
            Thread.sleep(200)
        }
        return false
    }

    @SuppressLint("MissingPermission")    // checked in onStartCommand
    private fun micLoop(s: Session) {
        // VOICE_RECOGNITION: the phone's mic, without call processing.
        // VOICE_COMMUNICATION: needed for the headset's mic (call mode).
        val source = if (usedHeadset) MediaRecorder.AudioSource.VOICE_COMMUNICATION else MediaRecorder.AudioSource.VOICE_RECOGNITION
        val minBuf = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val frame = ShortArray(RATE / 10)               // 100 ms
        var lastRestart = 0L
        var restarts = 0
        try {
            while (running) {
                val rec = AudioRecord(source, RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, maxOf(minBuf, RATE))
                var dead = 0                            // frames in a row of digital silence
                var restart = false
                try {
                    rec.startRecording()
                    while (running && !restart) {
                        var got = 0
                        while (got < frame.size && running) {
                            val n = rec.read(frame, got, frame.size - got)
                            if (n < 0) throw IllegalStateException("AudioRecord.read: $n")
                            got += n
                        }
                        if (got != frame.size) continue
                        s.onFrame(frame.copyOf())
                        // A live mic, even in a silent room, never reads all
                        // but zero; Android silencing the capture (another app
                        // took the mic, or the headset link went) does. 7 Oct:
                        // the mic read zeros for 9 minutes and nothing said so.
                        if (frame.all { it in -DEAD_LEVEL..DEAD_LEVEL }) dead++ else {
                            if (restarts > 0) { s.log("mic-back", mapOf("restarts" to restarts)); restarts = 0; Bus.status("Listening") }
                            dead = 0
                        }
                        if (dead == DEAD_FRAMES && micWatch) {
                            val notes = micNotes(rec)
                            s.log("mic-dead", notes)
                            if (System.currentTimeMillis() - lastRestart > 30_000) {
                                lastRestart = System.currentTimeMillis()
                                restarts++
                                Bus.line("error", "Mic went silent; restarting it")
                                restart = true
                            } else {
                                Bus.line("error", "Mic still silent" + if (notes["silenced"] == true) ": another app has it" else "")
                                Bus.status("Mic silent: type, or stop and start Jarvis")
                                beeper?.beep(Beep.FAIL)
                            }
                        }
                    }
                } finally {
                    try { rec.stop() } catch (_: Exception) {}
                    rec.release()
                }
                if (restart && usedHeadset) {
                    if (JarvisCall.active) JarvisCall.requestBluetooth() else routeToHeadset()
                    Thread.sleep(500)
                }
            }
        } catch (e: Exception) {
            Bus.line("error", "Mic: ${e.message}")
            Bus.status("Mic stopped: ${e.message}")
        }
    }

    /** Why the mic might be silent, for the journal. */
    private fun micNotes(rec: AudioRecord): Map<String, Any?> {
        val am = getSystemService(Context.AUDIO_SERVICE) as AudioManager
        val notes = LinkedHashMap<String, Any?>()
        notes["callRoute"] = if (JarvisCall.active) JarvisCall.route else "no call"
        notes["mode"] = am.mode
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) notes["commDevice"] = am.communicationDevice?.type
        notes["headsetNow"] = headsetAvailable()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            notes["silenced"] = rec.activeRecordingConfiguration?.isClientSilenced
            notes["otherRecorders"] = am.activeRecordingConfigurations.size - 1
        }
        return notes
    }

    /** Send the mic (and replies) through the Bluetooth headset, the v0.6 way. Returns false if there isn't one. */
    private fun routeToHeadset(): Boolean {
        val am = getSystemService(Context.AUDIO_SERVICE) as AudioManager
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            if (checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) return false
            val dev = am.availableCommunicationDevices.firstOrNull {
                it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO || it.type == AudioDeviceInfo.TYPE_BLE_HEADSET
            } ?: return false
            am.mode = AudioManager.MODE_IN_COMMUNICATION
            return am.setCommunicationDevice(dev)
        }
        @Suppress("DEPRECATION")
        run {
            if (!am.isBluetoothScoAvailableOffCall) return false
            am.mode = AudioManager.MODE_IN_COMMUNICATION
            am.startBluetoothSco()
            am.isBluetoothScoOn = true
        }
        return true
    }

    /**
     * On the v0.6 route a hang-up press drops the headset link and Android
     * says nothing more (see [JarvisCall]); Jarvis then carried on with no
     * sound in the headphones. So the link going down, once it was up, ends
     * Jarvis like a hang-up. (Where the audio system manages the link, the
     * press does nothing and this never fires: the call route is the fix.)
     */
    private fun watchHeadsetLink() {
        var wasUp = false
        val r = object : BroadcastReceiver() {
            override fun onReceive(ctx: Context?, intent: Intent?) {
                when (intent?.getIntExtra(AudioManager.EXTRA_SCO_AUDIO_STATE, -1)) {
                    AudioManager.SCO_AUDIO_STATE_CONNECTED -> wasUp = true
                    AudioManager.SCO_AUDIO_STATE_DISCONNECTED -> if (wasUp && running) hangUp("headset link dropped")
                }
            }
        }
        scoWatch = r
        val f = IntentFilter(AudioManager.ACTION_SCO_AUDIO_STATE_UPDATED)
        if (Build.VERSION.SDK_INT >= 33) registerReceiver(r, f, Context.RECEIVER_NOT_EXPORTED)
        else @Suppress("UnspecifiedRegisterReceiverFlag") registerReceiver(r, f)
    }

    /** The end-call button (or the link it drops): stop, as the notification's Stop does. Main thread. */
    private fun hangUp(why: String) {
        if (!running) return
        session?.log("hangup", mapOf("why" to why))
        Bus.line("tool", "hung up ($why)")
        stopEverything()
        stopSelf()
        Thread { playEndTone() }.start()
    }

    private fun tearDownRoute() {
        scoWatch?.let { try { unregisterReceiver(it) } catch (_: Exception) {} }; scoWatch = null
        JarvisCall.onHangUp = null
        JarvisCall.onRoute = null
        JarvisCall.end()
        if (routedV06) {
            routedV06 = false
            val am = getSystemService(Context.AUDIO_SERVICE) as AudioManager
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) am.clearCommunicationDevice()
            else @Suppress("DEPRECATION") run { am.stopBluetoothSco(); am.isBluetoothScoOn = false }
            am.mode = AudioManager.MODE_NORMAL
        }
    }

    private fun stopEverything() {
        running = false
        scoWatch?.let { try { unregisterReceiver(it) } catch (_: Exception) {} }; scoWatch = null
        session?.close(); session = null
        micThread?.join(500); micThread = null
        vad?.close(); vad = null            // after the mic thread: it may be mid-inference
        player?.close(); player = null
        beeper?.close(); beeper = null
        tearDownRoute()
        wakeLock?.let { if (it.isHeld) it.release() }; wakeLock = null
        Bus.question(null)
        Bus.running(false)
        Handler(Looper.getMainLooper()).post { FloatingBubble.detach() }
        Bus.status("Off")
    }

    override fun onDestroy() {
        if (running) stopEverything()
        super.onDestroy()
    }

    // ---- notification: required for a foreground service, and the one place
    // the status shows with the screen off.
    private fun notification(text: String): Notification {
        val nm = getSystemService(NotificationManager::class.java)
        if (nm.getNotificationChannel(CHANNEL) == null) {
            nm.createNotificationChannel(NotificationChannel(CHANNEL, "Jarvis listening", NotificationManager.IMPORTANCE_LOW))
        }
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        val stop = PendingIntent.getService(this, 1, Intent(this, JarvisService::class.java).setAction(ACTION_STOP), PendingIntent.FLAG_IMMUTABLE)
        val talk = PendingIntent.getService(this, 2, Intent(this, JarvisService::class.java).setAction(ACTION_TALK), PendingIntent.FLAG_IMMUTABLE)
        return Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("Jarvis")
            .setContentText(text)
            .setContentIntent(open)
            .setOngoing(true)
            .addAction(Notification.Action.Builder(null, "Talk", talk).build())
            .addAction(Notification.Action.Builder(null, "Stop", stop).build())
            .build()
    }

    private fun updateNotification(text: String) {
        if (!running) return
        getSystemService(NotificationManager::class.java).notify(NOTIFY_ID, notification(text))
    }

    companion object {
        const val VERSION = "0.12"
        private const val DEAD_LEVEL: Short = 2
        private const val DEAD_FRAMES = 40             // 4 s
        const val ACTION_STOP = "app.jarvisvoice.STOP"
        const val ACTION_TALK = "app.jarvisvoice.TALK"
        const val ACTION_TEXT = "app.jarvisvoice.TEXT"
        const val ACTION_ANSWER = "app.jarvisvoice.ANSWER"
        const val ACTION_SETTINGS = "app.jarvisvoice.SETTINGS"
        const val EXTRA_TEXT = "text"
        const val EXTRA_YES = "yes"
        private const val CHANNEL = "jarvis"
        private const val NOTIFY_ID = 1
    }
}
