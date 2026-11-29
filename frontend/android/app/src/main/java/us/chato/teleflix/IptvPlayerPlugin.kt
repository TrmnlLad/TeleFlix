package us.chato.teleflix

import android.content.Intent
import com.getcapacitor.JSObject
import com.getcapacitor.Plugin
import com.getcapacitor.PluginCall
import com.getcapacitor.PluginMethod
import com.getcapacitor.annotation.CapacitorPlugin

/**
 * Custom Capacitor plugin that fronts the native IPTV player. The actual
 * playback happens in [IptvPlayerActivity] (ExoPlayer + SurfaceView, fullscreen).
 *
 * Two methods exposed to JS:
 *   - start({ src, sessionId, title }) — launches the player Activity
 *   - stop() — broadcasts an intent the Activity listens for, finishing it
 *
 * Two events emitted to JS:
 *   - "release" — fired from IptvPlayerActivity.onDestroy on EVERY teardown
 *     path (back, onPause, error, completion, broadcast stop). Carries
 *     { sessionId, reason } so the JS side can call POST
 *     /iptv/stream/release/{sessionId} as a redundant guarantee on top of
 *     the native HTTP release the Activity also does itself.
 *   - "error" — fired on PlaybackException with { kind, message }.
 *
 * The Activity uses [INSTANCE] to call back into notifyListeners. This is
 * a singleton because Capacitor plugins are per-bridge (per-Activity), and
 * MainActivity is singleTask, so there's only ever one bridge alive.
 */
@CapacitorPlugin(name = "IptvPlayer")
class IptvPlayerPlugin : Plugin() {
    companion object {
        @Volatile
        var INSTANCE: IptvPlayerPlugin? = null
            private set
    }

    override fun load() {
        super.load()
        INSTANCE = this
    }

    override fun handleOnDestroy() {
        super.handleOnDestroy()
        if (INSTANCE === this) INSTANCE = null
    }

    @PluginMethod
    fun start(call: PluginCall) {
        val src = call.getString("src")
        val sessionId = call.getString("sessionId") ?: ""
        val title = call.getString("title") ?: "Live"
        // mode: "live" (default — IPTV streams, no scrubbing, slot semantics
        // upstream) or "vod" (extracted ad-free m3u8s, controller bar with
        // seek). Default of "live" preserves backward compat with every
        // existing JS caller that doesn't pass mode.
        val mode = call.getString("mode") ?: "live"
        if (src.isNullOrBlank()) {
            call.reject("missing src")
            return
        }
        val ctx = context
        val intent = Intent(ctx, IptvPlayerActivity::class.java).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            putExtra("src", src)
            putExtra("sessionId", sessionId)
            putExtra("title", title)
            putExtra("mode", mode)
        }
        ctx.startActivity(intent)
        call.resolve()
    }

    @PluginMethod
    fun stop(call: PluginCall) {
        // Activity listens on this broadcast and finishes itself. The
        // release event fires from its onDestroy as a single source of truth.
        // sessionId targets a SPECIFIC Activity — without it, a stale stop
        // broadcast queued by a tearing-down React effect can land on a
        // freshly-launched Activity (different sessionId) and kill it,
        // producing the "fullscreen → blackscreen → exit → loop" symptom.
        // The Activity's stopReceiver checks the targetSessionId against
        // its own; mismatches are ignored. Empty/missing target means
        // "any active player" — preserves the prior unconditional-stop
        // semantics for callers that don't pass a sessionId.
        val targetSessionId = call.getString("sessionId") ?: ""
        val intent = Intent(IptvPlayerActivity.ACTION_STOP).apply {
            putExtra("targetSessionId", targetSessionId)
        }
        context.sendBroadcast(intent)
        call.resolve()
    }

    /**
     * In-place source switch on a running Activity. Broadcasts
     * ACTION_SWITCH_SOURCE with the new src + sessionId target. The
     * Activity's switchSourceReceiver picks it up and calls
     * player.stop() + setMediaItem(new) + prepare() without finishing.
     *
     * Used for provider chip switches (streamwish → voe) — keeps the
     * codec + Activity alive across the source change, eliminating the
     * double-Activity race on Pi 4 that crashed the codec subsystem.
     *
     * If no Activity matches the sessionId (e.g. it was already
     * finished), the broadcast is a silent no-op — caller's release
     * listener handles the resume-button affordance.
     */
    @PluginMethod
    fun switchSource(call: PluginCall) {
        val src = call.getString("src")
        // Two distinct fields:
        //   targetSessionId — the sessionId the Activity is CURRENTLY
        //                     bound to (the filter for "which Activity
        //                     should react to this broadcast"). Falls
        //                     back to sessionId for VOD provider-chip
        //                     switches where the session doesn't change.
        //   newSessionId    — the sessionId the Activity should ADOPT
        //                     after the switch. Empty = no rename
        //                     (preserves the VOD provider-chip behavior).
        //                     Set when the JS-side slot.acquire minted
        //                     a fresh session for a channel switch so
        //                     subsequent stop/refresh broadcasts find
        //                     this Activity.
        val newSessionId = call.getString("sessionId") ?: ""
        val targetSessionId = call.getString("targetSessionId") ?: newSessionId
        val title = call.getString("title") ?: ""
        if (src.isNullOrBlank()) {
            call.reject("missing src")
            return
        }
        val intent = Intent(IptvPlayerActivity.ACTION_SWITCH_SOURCE).apply {
            putExtra("targetSessionId", targetSessionId)
            putExtra("newSessionId", newSessionId)
            putExtra("src", src)
            putExtra("title", title)
        }
        context.sendBroadcast(intent)
        call.resolve()
    }

    /**
     * In-place refresh of the running Activity's current src. Used by
     * NativeIptvPlayer's playerEpoch effect (LivePage's onFatalError
     * recovery chain) to force ExoPlayer to re-fetch the m3u8 through
     * our proxy WITHOUT destroying the Activity / SurfaceView.
     *
     * Why this is the load-bearing fix on Pi 4: see the
     * IptvPlayerActivity.ACTION_REFRESH companion comment. tl;dr —
     * LineageOS rpi4_tv's minigbm_gbm_mesa graphics allocator SIGABRTs
     * on rapid Surface destroy+recreate, killing our app. Refreshing
     * in place keeps Surface alive.
     */
    @PluginMethod
    fun refresh(call: PluginCall) {
        val targetSessionId = call.getString("sessionId") ?: ""
        val intent = Intent(IptvPlayerActivity.ACTION_REFRESH).apply {
            putExtra("targetSessionId", targetSessionId)
        }
        context.sendBroadcast(intent)
        call.resolve()
    }

    /** Called by [IptvPlayerActivity] on every teardown path. */
    fun emitRelease(sessionId: String, reason: String) {
        val payload = JSObject().apply {
            put("sessionId", sessionId)
            put("reason", reason)
        }
        notifyListeners("release", payload)
    }

    /** Called by [IptvPlayerActivity] on PlaybackException. */
    fun emitError(kind: String, message: String) {
        val payload = JSObject().apply {
            put("kind", kind)
            put("message", message)
        }
        notifyListeners("error", payload)
    }
}
