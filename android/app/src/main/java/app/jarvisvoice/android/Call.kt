package app.jarvisvoice.android

import android.content.ComponentName
import android.content.Context
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.OutcomeReceiver
import android.telecom.CallAudioState
import android.telecom.CallEndpoint
import android.telecom.CallEndpointException
import android.telecom.Connection
import android.telecom.ConnectionRequest
import android.telecom.ConnectionService
import android.telecom.DisconnectCause
import android.telecom.PhoneAccount
import android.telecom.PhoneAccountHandle
import android.telecom.TelecomManager
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * Jarvis as a phone call (v0.7), so the end-call button hangs it up.
 *
 * 30 Sep 2026: "the hang-up button doesn't work"; wanted: the end-call
 * button on the headset (or the car) ends the call with Jarvis, as it ends a
 * phone call. Why it didn't: with the headset's mic in use, Android holds the
 * headset link as a "virtual call" that Telecom knows nothing about. A
 * hang-up press (Bluetooth HFP AT+CHUP) then either just drops that link
 * (HeadsetSystemInterface.hangupCall: isVirtualCallStarted -> stop it) or,
 * where audio manages the link, does nothing at all; the app is told nothing
 * either way.
 *
 * A self-managed call is a real call to Telecom. Bluetooth's in-call service
 * includes self-managed calls (its manifest sets INCLUDE_SELF_MANAGED_CALLS)
 * and hangs up the foreground one on AT+CHUP, which reaches
 * [JarvisConnection.onDisconnect]. Telecom also routes the call's audio to the
 * headset, sets call mode, and shows "Jarvis" as the caller on a car's screen.
 * (Checked against AOSP main, 30 Sep 2026: BluetoothInCallService.hangupCall,
 * HeadsetSystemInterface.hangupCall, TelecomServiceImpl.endCallInternal.)
 *
 * Can't be tested fully without a phone and a headset: the emulator has no
 * Bluetooth. What the emulator does test (tools/ui_smoke.py): the call is
 * placed and goes active, and the system's end-call key -- which reaches the
 * call through Telecom the same way the headset's does -- stops Jarvis.
 */
object JarvisCall {
    private const val ACCOUNT_ID = "jarvis"

    @Volatile private var connection: JarvisConnection? = null
    @Volatile private var activeLatch = CountDownLatch(1)
    @Volatile private var failure: String? = null
    /** Called (on the main thread) when the call is ended from outside: the end-call button. */
    @Volatile var onHangUp: ((String) -> Unit)? = null
    /** The call's audio route as Telecom last reported it, e.g. "bluetooth", "earpiece". */
    @Volatile var route: String = "unknown"
        private set
    @Volatile private var bluetoothEndpoint: CallEndpoint? = null

    val active: Boolean get() = connection != null

    fun handle(ctx: Context) = PhoneAccountHandle(ComponentName(ctx, JarvisConnectionService::class.java), ACCOUNT_ID)

    /**
     * Place the call and wait for it to go active. Returns null when it's up,
     * else why not (the caller then routes audio the v0.6 way).
     */
    fun start(ctx: Context, timeoutMs: Long = 5_000): String? {
        val tm = ctx.getSystemService(TelecomManager::class.java) ?: return "no Telecom service"
        return try {
            val h = handle(ctx)
            tm.registerPhoneAccount(PhoneAccount.builder(h, "Jarvis")
                .setCapabilities(PhoneAccount.CAPABILITY_SELF_MANAGED)
                .setSupportedUriSchemes(listOf(PhoneAccount.SCHEME_SIP))
                .build())
            if (!tm.isOutgoingCallPermitted(h)) return "Telecom won't allow a call now (another call on?)"
            failure = null
            route = "unknown"
            activeLatch = CountDownLatch(1)
            tm.placeCall(Uri.fromParts(PhoneAccount.SCHEME_SIP, "jarvis", null), Bundle().apply {
                putParcelable(TelecomManager.EXTRA_PHONE_ACCOUNT_HANDLE, h)
            })
            if (!activeLatch.await(timeoutMs, TimeUnit.MILLISECONDS)) "the call didn't start within ${timeoutMs / 1000}s"
            else failure
        } catch (e: Exception) {
            e.toString()
        }
    }

    /** End it from this side (Stop, or falling back to the v0.6 route). Doesn't call [onHangUp]. */
    fun end() {
        val c = connection ?: return
        connection = null
        bluetoothEndpoint = null
        try {
            c.setDisconnected(DisconnectCause(DisconnectCause.LOCAL))
            c.destroy()
        } catch (_: Exception) {
        }
    }

    /** Ask Telecom to put the call on the Bluetooth headset (it usually does by itself). */
    fun requestBluetooth() {
        val c = connection ?: return
        try {
            if (Build.VERSION.SDK_INT >= 34) {
                val ep = bluetoothEndpoint ?: return
                c.requestCallEndpointChange(ep, { it.run() }, object : OutcomeReceiver<Void, CallEndpointException> {
                    override fun onResult(result: Void?) {}
                    override fun onError(error: CallEndpointException) {}
                })
            } else {
                @Suppress("DEPRECATION")
                c.setAudioRoute(CallAudioState.ROUTE_BLUETOOTH)
            }
        } catch (_: Exception) {
        }
    }

    // ---- from the ConnectionService (main thread)

    internal fun created(c: JarvisConnection) {
        connection = c
        activeLatch.countDown()
    }

    internal fun failed(why: String) {
        failure = why
        activeLatch.countDown()
    }

    internal fun hungUp(c: JarvisConnection, why: String) {
        if (connection !== c) return          // ended from this side already
        connection = null
        bluetoothEndpoint = null
        try {
            c.setDisconnected(DisconnectCause(DisconnectCause.LOCAL))
            c.destroy()
        } catch (_: Exception) {
        }
        onHangUp?.invoke(why)
    }

    /** Told of each route change after the first (journal: where the audio went when the mic went quiet). */
    @Volatile var onRoute: ((String) -> Unit)? = null

    internal fun routeChanged(name: String) {
        val was = route
        route = name
        if (was != name && was != "unknown") onRoute?.invoke("$was -> $name")
    }

    internal fun endpoints(list: List<CallEndpoint>) {
        if (Build.VERSION.SDK_INT >= 34) bluetoothEndpoint = list.firstOrNull { it.endpointType == CallEndpoint.TYPE_BLUETOOTH }
    }
}

/** Telecom binds to this to create the call Jarvis places. */
class JarvisConnectionService : ConnectionService() {
    override fun onCreateOutgoingConnection(account: PhoneAccountHandle?, request: ConnectionRequest?): Connection {
        val c = JarvisConnection()
        c.connectionProperties = Connection.PROPERTY_SELF_MANAGED
        c.audioModeIsVoip = true
        c.setAddress(request?.address, TelecomManager.PRESENTATION_ALLOWED)
        c.setCallerDisplayName("Jarvis", TelecomManager.PRESENTATION_ALLOWED)
        c.setActive()
        JarvisCall.created(c)
        return c
    }

    override fun onCreateOutgoingConnectionFailed(account: PhoneAccountHandle?, request: ConnectionRequest?) {
        JarvisCall.failed("Telecom refused the call")
    }
}

class JarvisConnection : Connection() {
    /** The end-call button: a Bluetooth headset or car (AT+CHUP), or the system. */
    override fun onDisconnect() = JarvisCall.hungUp(this, "end-call button")
    override fun onAbort() = JarvisCall.hungUp(this, "aborted")
    /** Another call took over; without hold support Telecom may ask us to hold. */
    override fun onHold() = JarvisCall.hungUp(this, "another call")

    @Deprecated("Deprecated in API 34")
    override fun onCallAudioStateChanged(state: CallAudioState?) {
        state ?: return
        JarvisCall.routeChanged(CallAudioState.audioRouteToString(state.route).lowercase())
    }

    override fun onCallEndpointChanged(endpoint: CallEndpoint) {
        JarvisCall.routeChanged(when (endpoint.endpointType) {
            CallEndpoint.TYPE_BLUETOOTH -> "bluetooth"
            CallEndpoint.TYPE_EARPIECE -> "earpiece"
            CallEndpoint.TYPE_SPEAKER -> "speaker"
            CallEndpoint.TYPE_WIRED_HEADSET -> "wired_headset"
            CallEndpoint.TYPE_STREAMING -> "streaming"
            else -> "unknown"
        })
    }

    override fun onAvailableCallEndpointsChanged(availableEndpoints: List<CallEndpoint>) =
        JarvisCall.endpoints(availableEndpoints)
}
