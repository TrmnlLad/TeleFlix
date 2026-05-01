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
        context.sendBroadcast(Intent(IptvPlayerActivity.ACTION_STOP))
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
