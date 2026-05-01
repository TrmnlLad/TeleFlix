package us.chato.teleflix

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.SurfaceView
import android.view.WindowManager
import androidx.appcompat.app.AppCompatActivity
import androidx.media3.common.MediaItem
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.DefaultLoadControl
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.ui.PlayerView

/**
 * Fullscreen ExoPlayer host. Spawned by [IptvPlayerPlugin.start]; finishes
 * itself on Back / onPause / error / external broadcast. Every teardown
 * path emits the "release" event back to JS via the plugin singleton.
 *
 * DUAL-MODE — the same Activity hosts two playback profiles, picked at
 * launch via the "mode" intent extra:
 *
 *   • "live" (default, IPTV) — bare SurfaceView, no controller bar, stall
 *     watchdog + in-Activity re-prepare on STATE_BUFFERING > 5s. Slot
 *     semantics are owned by the JS side: NativeIptvPlayer POSTs
 *     /iptv/stream/release/{sessionId} on the release event we emit.
 *
 *   • "vod" (extracted ad-free m3u8) — PlayerView with useController=true.
 *     The default controller bar is D-pad navigable (play/pause, seek,
 *     fullscreen toggle). NO stall recovery: VOD legitimately enters
 *     BUFFERING during user-initiated seek, and re-preparing mid-seek
 *     would regress badly. ExoPlayer's own retry handles VOD network
 *     blips. NO slot release: VOD streams are direct CDN URLs, no
 *     upstream slot to free.
 *
 * The release+error event chain is identical in both modes — JS-side
 * components decide what (if anything) to do on those events.
 *
 * Buffer config is shared across modes for v1 (5/30/2/4s). Live tuning is
 * acceptably tight for VOD; revisit if VOD playback feels rebuffer-heavy.
 */
@OptIn(UnstableApi::class)
class IptvPlayerActivity : AppCompatActivity() {
    companion object {
        const val ACTION_STOP = "us.chato.teleflix.IPTV_PLAYER_STOP"
        // Stall recovery (LIVE ONLY): when ExoPlayer enters STATE_BUFFERING
        // and stays there past STALL_THRESHOLD_MS *after* we've already
        // played at least once (so cold-start manifest fetches don't trip
        // it), assume an upstream signed-token expiry or a transient
        // network hiccup that ExoPlayer's internal retry didn't recover
        // from. Re-prepare in place — SurfaceView stays bound, brief
        // buffering flash, m3u8 re-fetch through proxy re-mints upstream
        // token. Bounded to RECOVERY_BUDGET attempts in RECOVERY_WINDOW_MS
        // so a permanently dead upstream eventually escalates to JS via
        // STALL_NETWORK error rather than hot-reloading forever.
        private const val STALL_THRESHOLD_MS = 5_000L
        private const val RECOVERY_WINDOW_MS = 60_000L
        private const val RECOVERY_BUDGET = 3
    }

    private var exoPlayer: ExoPlayer? = null
    private var sessionId: String = ""
    private var currentSrc: String = ""
    private var releaseReason: String = "unknown"
    private var mode: String = "live"
    private var haveReachedReady: Boolean = false
    private var stallRecoveryAttempts: Int = 0
    private var stallRecoveryWindowStart: Long = 0L
    private val handler = Handler(Looper.getMainLooper())

    private val stallRecoveryRunnable = Runnable {
        val player = exoPlayer ?: return@Runnable
        if (player.playbackState != Player.STATE_BUFFERING) return@Runnable
        attemptStallRecovery()
    }

    private fun attemptStallRecovery() {
        val player = exoPlayer ?: return
        val now = System.currentTimeMillis()
        if (now - stallRecoveryWindowStart > RECOVERY_WINDOW_MS) {
            stallRecoveryAttempts = 0
            stallRecoveryWindowStart = now
        }
        if (stallRecoveryAttempts >= RECOVERY_BUDGET) {
            // Self-heal exhausted. Escalate to JS — kind contains "NETWORK"
            // so the JS classifier in iptv-player.tsx routes through the
            // network/refresh path, which can do a full Activity restart
            // (startNativeIptv) as a last resort.
            IptvPlayerPlugin.INSTANCE?.emitError(
                kind = "STALL_NETWORK",
                message = "Playback stalled and in-Activity recovery exhausted",
            )
            releaseReason = "stall_giveup"
            finish()
            return
        }
        stallRecoveryAttempts++
        // stop() → IDLE, setMediaItem + prepare() re-fetches the m3u8 from
        // the proxy. The proxy's iptv_stream_live_m3u8 handler always calls
        // _fetch_and_rewrite_m3u8 which re-mints the upstream signed token
        // as a side effect, so this single call covers both "transient
        // network hiccup" and "token expired silently" cases.
        player.stop()
        player.setMediaItem(MediaItem.fromUri(currentSrc))
        player.prepare()
        player.playWhenReady = true
    }

    private val stopReceiver = object : BroadcastReceiver() {
        override fun onReceive(c: Context?, intent: Intent?) {
            releaseReason = "stopped_by_js"
            finish()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        sessionId = intent.getStringExtra("sessionId") ?: ""
        mode = intent.getStringExtra("mode") ?: "live"
        val src = intent.getStringExtra("src") ?: run {
            releaseReason = "no_src"
            finish()
            return
        }
        currentSrc = src

        // Mode-aware LoadControl. Live wants low latency, VOD wants a
        // bigger buffer for jitter absorption — but NOT so big that
        // Android's lowmemory killer evicts the Capacitor WebView
        // backing the rest of the app. The first attempt (50s/120s
        // with setPrioritizeTimeOverSizeThresholds=true) was too
        // aggressive: ExoPlayer's buffer alone hit 75-150MB at 1080p
        // bitrates, on top of the WebView's ~150MB heap, on top of
        // Android system overhead — Android responded by evicting the
        // WebView's renderer process, and on app return the user got
        // a fresh JS context (profile state lost, page reload).
        //
        // 20s/60s without prioritizeTime gives ~16-32MB ExoPlayer
        // buffer at typical bitrates, which is plenty for absorbing
        // 5-10s of upstream jitter without putting the rest of the
        // app at risk. Empirically smooth on Pi 4 and not OOM-prone.
        val loadControl = if (mode == "vod") {
            DefaultLoadControl.Builder()
                .setBufferDurationsMs(
                    /* minBufferMs                       = */ 20_000,
                    /* maxBufferMs                       = */ 60_000,
                    /* bufferForPlaybackMs               = */ 1_500,
                    /* bufferForPlaybackAfterRebufferMs  = */ 5_000,
                )
                // Default size budget (~16MB) enforced. ExoPlayer caps
                // buffer at the smaller of (60s, 16MB) — at 5Mbps that
                // resolves to about 25s of segments, which is the
                // sweet spot for smoothness without bloat.
                .setBackBuffer(
                    /* backBufferDurationMs        = */ 15_000,
                    /* retainBackBufferFromKeyframe = */ true,
                )
                .build()
        } else {
            DefaultLoadControl.Builder()
                // Live IPTV: small buffer = low latency, snappy channel
                // switches, mirrors the hls.js liveSyncDuration=6s in
                // iptv-player.tsx for behavioral parity across players.
                .setBufferDurationsMs(
                    /* minBufferMs                       = */ 5_000,
                    /* maxBufferMs                       = */ 30_000,
                    /* bufferForPlaybackMs               = */ 2_000,
                    /* bufferForPlaybackAfterRebufferMs  = */ 4_000,
                )
                .build()
        }

        val player = ExoPlayer.Builder(this)
            .setLoadControl(loadControl)
            .build()

        // View setup — branches on mode. Both flows attach the same player
        // instance; the only difference is whether a controller bar is
        // shown. PlayerView's controller is D-pad navigable out of the box
        // (play/pause, seek, fullscreen toggle).
        if (mode == "vod") {
            val playerView = PlayerView(this)
            playerView.player = player
            playerView.useController = true
            playerView.setShowBuffering(PlayerView.SHOW_BUFFERING_WHEN_PLAYING)
            // Reasonable defaults for TV: don't auto-hide too aggressively
            // while paused; show controller on first launch so the user
            // sees it without needing a D-pad press.
            playerView.controllerShowTimeoutMs = 5_000
            playerView.controllerHideOnTouch = false
            setContentView(playerView)
        } else {
            val surface = SurfaceView(this)
            setContentView(surface)
            player.setVideoSurfaceView(surface)
        }

        player.setMediaItem(MediaItem.fromUri(src))
        player.playWhenReady = true
        player.prepare()
        player.addListener(object : Player.Listener {
            override fun onPlayerError(error: PlaybackException) {
                IptvPlayerPlugin.INSTANCE?.emitError(
                    kind = error.errorCodeName,
                    message = error.message ?: "playback error",
                )
                releaseReason = "error"
                finish()
            }

            override fun onPlaybackStateChanged(state: Int) {
                when (state) {
                    Player.STATE_BUFFERING -> {
                        // Stall recovery is LIVE-ONLY. VOD legitimately
                        // buffers during user-initiated seek; running the
                        // re-prepare watchdog there would yank the player
                        // out of a pending seek and is the wrong move.
                        if (mode != "live") return
                        // Cold-start: the very first BUFFERING is the
                        // initial m3u8 + first-segment fetch. Don't time
                        // it out — the player's doing its job, not stuck.
                        if (!haveReachedReady) return
                        handler.removeCallbacks(stallRecoveryRunnable)
                        handler.postDelayed(stallRecoveryRunnable, STALL_THRESHOLD_MS)
                    }
                    Player.STATE_READY -> {
                        haveReachedReady = true
                        handler.removeCallbacks(stallRecoveryRunnable)
                    }
                    Player.STATE_ENDED -> {
                        handler.removeCallbacks(stallRecoveryRunnable)
                        releaseReason = "ended"
                        finish()
                    }
                    else -> { /* IDLE — no-op; happens transiently during recovery */ }
                }
            }
        })
        exoPlayer = player

        registerStopReceiver()
    }

    private fun registerStopReceiver() {
        val filter = IntentFilter(ACTION_STOP)
        // RECEIVER_NOT_EXPORTED requires API 33+; fall back to plain register
        // on older Pi 4 ATV builds (still safe — only this app sends the action).
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(stopReceiver, filter, Context.RECEIVER_NOT_EXPORTED)
        } else {
            @Suppress("UnspecifiedRegisterReceiverFlag")
            registerReceiver(stopReceiver, filter)
        }
    }

    override fun onPause() {
        super.onPause()
        // Backgrounding releases the slot proactively (live) and exits the
        // player (vod). Without this, leaving the app via Home button
        // leaks the upstream slot until the 5-min idle reaper sweeps.
        if (!isFinishing) {
            releaseReason = "paused"
            finish()
        }
    }

    override fun onDestroy() {
        handler.removeCallbacks(stallRecoveryRunnable)
        try {
            unregisterReceiver(stopReceiver)
        } catch (_: IllegalArgumentException) {
            // Already unregistered — ignore.
        }
        exoPlayer?.release()
        exoPlayer = null
        // Single source of truth for emitting the release event. JS side
        // listens via IptvPlayer.addListener('release', ...). Live IPTV
        // path POSTs to /iptv/stream/release as a redundant HTTP cleanup;
        // VOD path ignores the event (no slot to free).
        IptvPlayerPlugin.INSTANCE?.emitRelease(sessionId, releaseReason)
        super.onDestroy()
    }
}
