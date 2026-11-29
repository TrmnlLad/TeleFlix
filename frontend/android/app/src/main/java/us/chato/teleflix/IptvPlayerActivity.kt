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
import androidx.media3.common.C
import androidx.media3.common.Format
import androidx.media3.common.MediaItem
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.DefaultHttpDataSource
import androidx.media3.datasource.HttpDataSource
import androidx.media3.exoplayer.DecoderReuseEvaluation
import androidx.media3.exoplayer.DefaultLoadControl
import androidx.media3.exoplayer.DefaultRenderersFactory
import androidx.media3.exoplayer.ExoPlaybackException
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.Renderer
import androidx.media3.exoplayer.trackselection.DefaultTrackSelector
import androidx.media3.exoplayer.hls.HlsMediaSource
import androidx.media3.exoplayer.mediacodec.MediaCodecInfo
import androidx.media3.exoplayer.mediacodec.MediaCodecSelector
import androidx.media3.exoplayer.mediacodec.MediaCodecUtil
import androidx.media3.exoplayer.upstream.DefaultLoadErrorHandlingPolicy
import androidx.media3.exoplayer.upstream.LoadErrorHandlingPolicy
import android.media.MediaFormat as AndroidMediaFormat
import androidx.media3.exoplayer.video.MediaCodecVideoRenderer
import androidx.media3.exoplayer.video.VideoRendererEventListener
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
        const val ACTION_SWITCH_SOURCE = "us.chato.teleflix.IPTV_PLAYER_SWITCH_SOURCE"
        // In-place re-prepare of the CURRENT src — used by the JS recovery
        // path (playerEpoch bump in LivePage) to force ExoPlayer to re-
        // fetch the m3u8 through our proxy WITHOUT destroying the Activity
        // / SurfaceView. Critical on Pi 4 / LineageOS rpi4_tv builds whose
        // minigbm_gbm_mesa graphics allocator service SIGABRTs (fdsan fd-
        // ownership violation) on rapid Surface destroy+recreate — which
        // takes our app down with it. Keeping the same Activity + Surface
        // across recovery cycles bypasses the buggy allocator entirely.
        const val ACTION_REFRESH = "us.chato.teleflix.IPTV_PLAYER_REFRESH"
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
        // Reverted to 5s in v48. The v47 bump to 35s combined with
        // an over-aggressive backend stale-serve produced "freeze
        // city" — the player buffered on the last frame for up to
        // 35 seconds during provider transients before any recovery
        // attempt. Fast recovery (5s → recreatePlayer → fresh m3u8)
        // is the correct UX for stalls: a brief 1-2s reconnect
        // glitch beats a 35s frozen frame. The Retry-After honoring
        // in FailFastOnConflictLoadErrorHandlingPolicy below still
        // lets ExoPlayer wait explicit cooldown windows when the
        // backend signals them via 409+Retry-After (that path
        // doesn't go through STALL_THRESHOLD_MS — it's an explicit
        // load-error retry-delay, not a buffering timeout).
        private const val STALL_THRESHOLD_MS = 5_000L
        private const val RECOVERY_WINDOW_MS = 60_000L
        // Tightened from 6 → 2. Burning 6 in-Activity recreates on HTTP
        // 410 (dead session / offline channel) kept fullscreen black for
        // ~15s while also firing POST /refresh from JS on every error —
        // the rate-limit amplifier. Two attempts is enough for a blip;
        // sustained IO failure belongs to LivePage's circuit-open wait.
        private const val RECOVERY_BUDGET = 2
        private const val COLD_START_THRESHOLD_MS = 15_000L
        // Widen give-up window so a recreate that errors at ~3s (typical
        // 410 on dead CDN) still counts as "fresh player failed" and
        // finishes instead of looping recreate until budget exhaustion.
        private const val RECREATE_GIVEUP_WINDOW_MS = 8_000L
        // Delay between onPlayerError and the local recreatePlayer call.
        // Two reasons it isn't zero: (1) lets the current ExoPlayer
        // listener stack unwind cleanly before release, avoiding a
        // re-entry through the same listener path; (2) absorbs the
        // micro-burst of error callbacks ExoPlayer can fire for a
        // single underlying failure (manifest load + segment load
        // can both error within ~50ms of each other from the same
        // upstream issue). The fast-fail check would otherwise count
        // the second callback as "recreated player errored
        // immediately" and finish() the Activity prematurely.
        private const val LOCAL_RECOVERY_DELAY_MS = 200L
        // Recovery delay specifically for VIDEO decode failures
        // (ERROR_CODE_DECODING_FAILED on MediaCodecVideoRenderer) — the
        // Pi 4 Codec2/V4L2 state-machine bug. 200ms is far too short for
        // the c2.android.avc.decoder to finish tearing down; rebuilding
        // that fast hands the fresh player a half-released codec that
        // re-faults instantly, which used to trip the fast-fail giveup
        // and kick the user out of fullscreen on a channel switch
        // (2026-06-10 "switch → black → drops out of fullscreen"). We
        // free the faulted codec immediately on error, then wait this
        // long before building the replacement so Codec2 fully releases.
        private const val DECODE_RECOVERY_DELAY_MS = 1800L
        // HTTP timeouts for the ExoPlayer HLS data source (see
        // buildAndPreparePlayer). Connect is fast — the source is the
        // on-device proxy over LAN. Read sits just above the backend's
        // ~8s per-request fetch deadline so a slow-but-working acquire
        // still lands, while a genuinely stuck socket aborts in ~10s
        // instead of blocking the loader far past any watchdog.
        private const val HTTP_CONNECT_TIMEOUT_MS = 6_000
        private const val HTTP_READ_TIMEOUT_MS = 10_000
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
    // Saved SurfaceView reference for live mode. Need this so
    // `recreatePlayer()` can attach a freshly-built ExoPlayer to the
    // same Surface — releasing the old player + spinning up a new one
    // gives us a fresh codec state machine (critical on Pi 4 / Codec2
    // / V4L2 where the codec gets stuck in a Released-mid-play state),
    // while keeping the SurfaceView alive avoids the Mesa GBM allocator
    // crash that fires on Surface destroy+recreate.
    private var surfaceView: SurfaceView? = null
    // Saved PlayerView reference for VOD mode. Same purpose as
    // surfaceView above but for the controller-bar variant.
    private var vodPlayerView: PlayerView? = null
    // Monotonic timestamp (ms) of the most recent recreatePlayer call.
    // Used by onPlayerError to detect "fresh player errored
    // immediately" — the signal that in-place recovery isn't working
    // for this codec/upstream state. In that case we skip the watchdog
    // and finish() the Activity right away so the WebView's
    // ReconnectingState UI becomes visible to the user.
    private var lastRecreateAtMs: Long = 0L
    // Audio-error-tolerant recovery flag (LIVE ONLY). Flipped to true
    // when onPlayerError reports an AudioRenderer error (typically
    // `c2.android.aac.decoder` ENOMEM under software-decode memory
    // pressure — observed 2026-05-28 ~15:26 device time, every channel
    // start hitting ERROR_CODE_DECODING_FAILED on MediaCodecAudioRenderer
    // ~5-7s in, looping recreatePlayer to no avail). When set,
    // buildAndPreparePlayer constructs the player with the audio track
    // disabled at the track-selector level so no AAC decoder is
    // initialized at all — video keeps playing without sound rather
    // than the user seeing a blackscreen + kick. Reset on every channel
    // switch / refresh so each fresh channel re-tries audio cleanly.
    private var audioTrackDisabled: Boolean = false

    private val stallRecoveryRunnable = Runnable {
        val player = exoPlayer ?: return@Runnable
        if (player.playbackState != Player.STATE_BUFFERING) return@Runnable
        attemptStallRecovery()
    }

    private val coldStartWatchdogRunnable = Runnable {
        if (haveReachedReady) return@Runnable
        IptvPlayerPlugin.INSTANCE?.emitError(
            kind = "COLD_START_TIMEOUT",
            message = "Playback never started within ${COLD_START_THRESHOLD_MS}ms of prepare",
        )
        releaseReason = "cold_start_timeout"
        finish()
    }

    // Local error-recovery runnable. Posted by onPlayerError (live mode)
    // with a brief LOCAL_RECOVERY_DELAY_MS delay so the current listener
    // stack unwinds before release, AND so a micro-burst of error
    // callbacks for the same underlying failure collapses into one
    // recreate instead of N.
    //
    // Posting this directly (instead of waiting for JS to dispatch a
    // refresh broadcast like prior versions did) is a deliberate
    // bypass of the JS round-trip — the WebView's JavaScript
    // execution is heavily throttled / paused while a fullscreen
    // Activity is on top of MainActivity. We observed 2.7s latency
    // between Activity.emitError and JS console.log of the same event
    // in production logs; relying on JS to drive recovery added
    // ~2-3s of frozen frame on every transient error
    // (PlaylistResetException, segment 410 token refresh races, etc.).
    // The fallback paths (cold-start watchdog, fast-fail on
    // RECREATE_GIVEUP_WINDOW_MS, JS-side launchFailures budget,
    // LivePage refetch + ReconnectingState) still provide the
    // give-up-and-let-the-user-see-recovery-UI escape valve.
    private val localRecoveryRunnable = Runnable {
        recreatePlayer()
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
        // Full ExoPlayer recreation (NOT just stop+setMediaItem+prepare).
        // On Pi 4 / Codec2 / V4L2, the codec instance can wedge in a
        // Released/UNINITIALIZED state after a stall — reusing it loops
        // the same error. Release the player to free the codec, then
        // build a fresh one against the same Surface. The proxy's
        // iptv_stream_live_m3u8 handler re-mints the upstream signed
        // token on every fetch, so the new prepare() call covers both
        // "transient network hiccup" and "token expired silently".
        recreatePlayer()
    }

    private val stopReceiver = object : BroadcastReceiver() {
        override fun onReceive(c: Context?, intent: Intent?) {
            // Per-Activity filter: ignore stop broadcasts targeting a
            // different sessionId. Empty target = "any" (legacy callers).
            // Without this filter, an effect cleanup queuing a stop
            // broadcast for Activity A could land on a freshly-launched
            // Activity B (different sid) and kill it — driving the
            // "tap → fullscreen → blackscreen → exit → loop" symptom on
            // the APK side.
            val target = intent?.getStringExtra("targetSessionId") ?: ""
            if (target.isNotEmpty() && target != sessionId) return
            releaseReason = "stopped_by_js"
            finish()
        }
    }

    /**
     * In-place source switch — receives ACTION_SWITCH_SOURCE broadcast
     * from [IptvPlayerPlugin.switchSource]. Calls player.stop() +
     * setMediaItem(new) + prepare() without finishing the Activity, so
     * the codec stays held and there's no destroy/recreate race.
     *
     * Why this matters: the provider chip switch (streamwish → voe)
     * used to remount the React component, which fired stop+start in
     * rapid succession. Even with proper sessionId targeting, two
     * Activity instances briefly co-existed; on Pi 4 the second
     * ExoPlayer's codec acquire could overlap with the first's release,
     * wedging the codec subsystem and crashing the OS. Doing the swap
     * IN-PLACE keeps a single codec/ExoPlayer instance alive across
     * the source change.
     *
     * Filtering by targetSessionId mirrors stopReceiver — empty target
     * = "any active player" preserves backward compat for callers that
     * don't track sessions.
     */
    private val switchSourceReceiver = object : BroadcastReceiver() {
        override fun onReceive(c: Context?, intent: Intent?) {
            val target = intent?.getStringExtra("targetSessionId") ?: ""
            if (target.isNotEmpty() && target != sessionId) return
            val newSrc = intent?.getStringExtra("src") ?: return
            if (newSrc.isBlank()) return
            // Sessions can rename without the src changing — e.g. a
            // reaper-hard-release on the backend means the JS-side
            // slot.acquire mints a fresh session even though the
            // user stayed on the same channel. Apply the rename FIRST
            // so even a no-src-change broadcast updates our stored
            // sessionId; otherwise the next target-filtered broadcast
            // (stop / refresh) would silently miss this Activity.
            val newSid = intent.getStringExtra("newSessionId") ?: ""
            if (newSid.isNotEmpty() && newSid != sessionId) {
                sessionId = newSid
            }
            if (newSrc == currentSrc) return
            // Cancel any in-flight stall recovery / cold-start /
            // local error recovery — the new source has its own
            // warm-up window. The local recovery one in particular
            // MUST be cancelled, otherwise it could fire mid-prepare
            // and recreate the player out from under the switch.
            handler.removeCallbacks(stallRecoveryRunnable)
            handler.removeCallbacks(coldStartWatchdogRunnable)
            handler.removeCallbacks(localRecoveryRunnable)
            haveReachedReady = false
            stallRecoveryAttempts = 0
            // Each new channel gets a fresh attempt at audio. The
            // disabled flag is sticky-per-channel (set by onPlayerError
            // when AAC OOMs), not sticky-per-session.
            audioTrackDisabled = false
            currentSrc = newSrc
            // Full player recreation so the channel switch gets a
            // fresh codec instance — critical on Pi 4 where the
            // existing codec can be in a wedged state from a prior
            // error on the previous channel. buildAndPreparePlayer
            // also re-arms the cold-start watchdog for live mode.
            recreatePlayer()
        }
    }

    /**
     * In-place "refresh current source" — same effect as the internal
     * stall_recovery path, but driven externally by JS via ACTION_REFRESH.
     * Used by NativeIptvPlayer's playerEpoch effect (LivePage's
     * onFatalError → setPlayerEpoch chain) so the React recovery key
     * forces a fresh m3u8 fetch + token re-mint WITHOUT destroying the
     * Activity / Surface. See ACTION_REFRESH companion comment for why
     * keeping the Activity alive is load-bearing on Pi 4 rpi4_tv builds.
     *
     * Target filtering identical to stopReceiver / switchSourceReceiver.
     * Resets the cold-start watchdog so a slow re-prepare doesn't get
     * killed by an in-flight watchdog from the previous prepare cycle.
     */
    private val refreshReceiver = object : BroadcastReceiver() {
        override fun onReceive(c: Context?, intent: Intent?) {
            val target = intent?.getStringExtra("targetSessionId") ?: ""
            if (target.isNotEmpty() && target != sessionId) return
            // Debounce against the local recovery path. When the
            // Activity is fullscreen, the WebView throttles JS so
            // every onPlayerError → JS → refreshNativeIptv
            // broadcast lags the Activity by 2-3s. By then the
            // Activity has already done its own local recreate
            // (see localRecoveryRunnable). Acting on this stale
            // broadcast would kill the freshly-prepared (or even
            // already-playing) player. Skip if any recreate
            // happened in the last RECREATE_GIVEUP_WINDOW_MS.
            val sinceRecreate = System.currentTimeMillis() - lastRecreateAtMs
            if (lastRecreateAtMs != 0L && sinceRecreate < RECREATE_GIVEUP_WINDOW_MS) {
                return
            }
            // Cancel all in-flight handler callbacks — refresh wins.
            handler.removeCallbacks(stallRecoveryRunnable)
            handler.removeCallbacks(coldStartWatchdogRunnable)
            handler.removeCallbacks(localRecoveryRunnable)
            haveReachedReady = false
            stallRecoveryAttempts = 0
            // JS-driven refresh = a fresh provider/CDN attempt; let
            // the new player try audio again from scratch.
            audioTrackDisabled = false
            // Full player recreation. See recreatePlayer docstring for
            // why we release+rebuild instead of stop+setMediaItem+
            // prepare on the existing player — required to escape the
            // Pi 4 codec stuck-in-Released-state pattern that loops
            // the same ERROR_CODE_DECODING_FAILED otherwise.
            recreatePlayer()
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

        // View setup once. The View hierarchy persists across player
        // recreations (recreatePlayer rebuilds the ExoPlayer but reuses
        // the SurfaceView / PlayerView created here). This keeps the
        // Surface alive across codec recovery — critical on Pi 4 where
        // Surface destroy+recreate cycles crash the Mesa GBM allocator.
        if (mode == "vod") {
            val playerView = PlayerView(this)
            playerView.useController = true
            playerView.setShowBuffering(PlayerView.SHOW_BUFFERING_WHEN_PLAYING)
            playerView.controllerShowTimeoutMs = 5_000
            playerView.controllerHideOnTouch = false
            vodPlayerView = playerView
            setContentView(playerView)
        } else {
            val surface = SurfaceView(this)
            surfaceView = surface
            setContentView(surface)
        }

        // Build the player, attach to View, start playback.
        exoPlayer = buildAndPreparePlayer(src)

        registerStopReceiver()
    }

    /**
     * Build an ExoPlayer, attach it to the persistent View (created in
     * onCreate), start playback for `src`, and wire the listener. Used
     * by both the initial onCreate path and `recreatePlayer()` — the
     * latter is invoked from the refresh/switchSource broadcast
     * receivers when we need to escape a stuck codec state.
     */
    private fun buildAndPreparePlayer(src: String): ExoPlayer {
        // Mode-aware LoadControl. Live wants low latency, VOD wants a
        // bigger buffer for jitter absorption — but NOT so big that
        // Android's lowmemory killer evicts the Capacitor WebView.
        // 20s/60s without prioritizeTime gives ~16-32MB ExoPlayer
        // buffer at typical bitrates. See onCreate-era comment for the
        // full reasoning; preserved verbatim across the refactor.
        val loadControl = if (mode == "vod") {
            DefaultLoadControl.Builder()
                .setBufferDurationsMs(
                    /* minBufferMs                       = */ 20_000,
                    /* maxBufferMs                       = */ 60_000,
                    /* bufferForPlaybackMs               = */ 1_500,
                    /* bufferForPlaybackAfterRebufferMs  = */ 5_000,
                )
                .setBackBuffer(
                    /* backBufferDurationMs        = */ 15_000,
                    /* retainBackBufferFromKeyframe = */ true,
                )
                .build()
        } else {
            // LIVE: tight buffer (2/8s) instead of 5/30s. The original
            // 30s ceiling held ~7-8 MB of compressed video state plus
            // 5-10 decoded YUV frames (~1.4 MB each at 720p) inside
            // the software AVC decoder. Combined with the WebView in
            // the background-paused MainActivity, the app heap got
            // tight enough that the Codec2 software AAC decoder
            // (c2.android.aac.decoder) couldn't allocate its output
            // buffer and self-released with ENOMEM (err 0xc/12), which
            // surfaced as MediaCodecAudioRenderer "Released state" 5-7s
            // into every channel start and kicked the user out. Trimming
            // the ceiling to 8s saves ~5-6 MB of compressed video state
            // and 1-2 decoded frames in flight — enough headroom for
            // the AAC decoder to live alongside software video decode
            // without rebuffering visibly (live HLS target-duration is
            // ~6s, so 8s still buffers ~1 segment of headroom past the
            // live edge). The `bufferForPlaybackAfterRebufferMs` drops
            // to 3s for symmetry.
            // Note: minBufferMs MUST be ≥ bufferForPlaybackAfterRebufferMs
            // (DefaultLoadControl.Builder.setBufferDurationsMs asserts this
            // and the Activity will fail to launch on a violation — happened
            // once on the first attempt with min=2000/afterRebuf=3000).
            DefaultLoadControl.Builder()
                .setBufferDurationsMs(
                    /* minBufferMs                       = */ 3_000,
                    /* maxBufferMs                       = */ 8_000,
                    /* bufferForPlaybackMs               = */ 1_500,
                    /* bufferForPlaybackAfterRebufferMs  = */ 3_000,
                )
                .build()
        }

        // RenderersFactory tuned for the Pi 4 codec stack — see
        // onCreate-era comment for forceDisableMediaCodecAsynchronousQueueing
        // + setEnableDecoderFallback reasoning. Pi4FormatChangeSafeRenderersFactory
        // additionally forces a full codec re-init (instead of in-place
        // reconfigure) on a mid-stream resolution/profile change — a
        // defensive measure for the hardware fallback path only.
        val renderersFactory = Pi4FormatChangeSafeRenderersFactory(this)
            .forceDisableMediaCodecAsynchronousQueueing()
            .setEnableDecoderFallback(true)
        if (mode == "live") {
            // LIVE ONLY: prefer SOFTWARE video decoding. The Pi 4's
            // hardware decoder (c2.v4l2.avc.decoder / bcm2835-codec)
            // wedges every time a live feed switches resolution or H.264
            // profile mid-stream (720p↔540p at content/ad boundaries):
            //   E V4L2Device: (CAPTURE_MPLANE)Failed to set format
            //   E bcm2835-codec: vidioc_s_fmt queue busy
            // The driver can't set a new decode format while the prior
            // codec's capture queue is still draining, so NEITHER in-place
            // reconfigure NOR full release+reinit survives a format change
            // — the V4L2 device wedges and a fresh MediaCodec binds to the
            // same busy node, making it unrecoverable in-process. Google's
            // software decoder (c2.android.avc.decoder) handles dynamic
            // resolution changes cleanly and is immune to this bug. The
            // Pi 4's quad A72 keeps up with the 540p-720p these streams
            // run at. Hardware stays as an init-time fallback (rarely, if
            // ever, reached for standard H.264). VOD is untouched —
            // extracted movie m3u8s don't switch resolution mid-stream and
            // benefit from hardware decode for long 1080p playback.
            renderersFactory.setMediaCodecSelector(LIVE_SOFTWARE_PREFERRED_CODEC_SELECTOR)
        }
        // Track selector — used to disable the audio track when a prior
        // playback hit a fatal AudioRenderer error (see onPlayerError
        // audio-tolerance branch). With audio disabled, no AAC decoder
        // is initialized at all, so the user gets silent live video
        // instead of being kicked back to the rail. Channel switch /
        // refresh clears the flag so each fresh channel tries audio
        // cleanly from scratch.
        val trackSelector = DefaultTrackSelector(this)
        if (mode == "live" && audioTrackDisabled) {
            trackSelector.parameters = trackSelector
                .buildUponParameters()
                .setTrackTypeDisabled(C.TRACK_TYPE_AUDIO, true)
                .build()
        }
        val player = ExoPlayer.Builder(this, renderersFactory)
            .setLoadControl(loadControl)
            .setTrackSelector(trackSelector)
            .build()

        // Wire the player to the persistent View hierarchy.
        if (mode == "vod") {
            vodPlayerView?.player = player
        } else {
            surfaceView?.let { player.setVideoSurfaceView(it) }
        }

        // Explicit HlsMediaSource factory with a fail-fast error policy
        // for HTTP 409 from our proxy. The default DefaultHlsPlaylistTracker
        // absorbs 4xx errors and retries the playlist load internally with
        // exponential backoff (~1s, 2s, 5s, 5s, 5s) before surfacing an
        // onPlayerError — empirically a 20-30s window during which the JS
        // side gets NO error signal, the Activity sits in a frozen frame,
        // and v35's RECREATE_GIVEUP_WINDOW_MS fast-fail logic never gets
        // its trigger to flip to the WebView's ReconnectingState UI.
        // FailFastLoadErrorHandlingPolicy returns C.TIME_UNSET (= don't
        // retry, surface immediately) specifically for the 409 we send
        // when our per-account circuit breaker is open — every other
        // error (network blip, 5xx, etc) keeps the default exponential-
        // backoff retry behavior. End result: ExoPlayer emits
        // onPlayerError within ~500ms of the first 409, JS sees it,
        // launches recreatePlayer; if THAT immediately re-errors the
        // v35 fast-fail kicks in and we exit to the Reconnecting UI
        // within ~3 seconds total.
        // Explicit HTTP timeouts (2026-06-10 freeze fix). media3's
        // DefaultHttpDataSource defaults to an 8s connect / 8s read —
        // but historically the proxy's m3u8 endpoint could hang for
        // 120-160s while it ground through dead provider hosts, so the
        // loader sat blocked far longer than any single socket timeout
        // (each manifest poll re-blocked). The backend now caps every
        // acquire/refresh at ~8s, so we tighten these to fail fast and
        // hand control to the stall/cold-start watchdogs + recovery
        // budget instead of freezing on a frame. CONNECT_TIMEOUT_MS
        // covers reaching the local proxy (always fast on LAN);
        // READ_TIMEOUT_MS (10s) sits just above the backend's 8s
        // deadline so a legitimately-slow-but-working acquire still
        // completes, while a truly stuck socket aborts promptly.
        val dataSourceFactory = DefaultHttpDataSource.Factory()
            .setConnectTimeoutMs(HTTP_CONNECT_TIMEOUT_MS)
            .setReadTimeoutMs(HTTP_READ_TIMEOUT_MS)
        val hlsFactory = HlsMediaSource.Factory(dataSourceFactory)
            .setLoadErrorHandlingPolicy(FailFastOnConflictLoadErrorHandlingPolicy())
        val mediaSource = hlsFactory.createMediaSource(MediaItem.fromUri(src))
        player.setMediaSource(mediaSource)
        player.playWhenReady = true
        player.prepare()
        if (mode == "live") {
            handler.postDelayed(coldStartWatchdogRunnable, COLD_START_THRESHOLD_MS)
        }
        player.addListener(playerListener)
        return player
    }

    /**
     * Release the current ExoPlayer and build a fresh one attached to
     * the same SurfaceView/PlayerView. THIS IS THE PI 4 CODEC ESCAPE.
     *
     * Why a full release+rebuild instead of player.stop()+setMediaItem()
     * +prepare(): the Pi 4 / LineageOS rpi4_tv Codec2 + V4L2 stack has a
     * codec state machine bug — after an `ERROR_CODE_DECODING_FAILED`
     * (often AAC decoder going IDLE → Released mid-prepare), the same
     * codec instance can't be reused. Subsequent setMediaItem+prepare
     * calls hit the same error in a loop. The ONLY recovery is to
     * release the player (which releases the codecs) and create a new
     * one — which acquires fresh codecs from Codec2.
     *
     * We keep the SurfaceView alive across this — the Mesa GBM
     * allocator crashes on Surface destroy+recreate, so View-level
     * reuse is load-bearing for system stability.
     */
    /**
     * Release the current ExoPlayer + its codecs without rebuilding.
     * Used by the video-decode-failure recovery path to free the
     * faulted Codec2 decoder IMMEDIATELY, so it has the full
     * DECODE_RECOVERY_DELAY_MS gap to tear down before the replacement
     * is built. Separate method (not inlined in the listener) to avoid
     * a recursive type-inference reference to `playerListener`.
     */
    private fun releaseFaultedPlayer() {
        exoPlayer?.let {
            it.removeListener(playerListener)
            it.release()
        }
        exoPlayer = null
    }

    private fun recreatePlayer() {
        exoPlayer?.let {
            it.removeListener(playerListener)
            it.release()
        }
        exoPlayer = null
        lastRecreateAtMs = System.currentTimeMillis()
        // currentSrc was set either by onCreate (initial) or by
        // switchSourceReceiver (channel change). Use it as the source
        // of truth for the fresh player.
        exoPlayer = buildAndPreparePlayer(currentSrc)
    }

    /**
     * Shared listener instance — re-attached by each player instance
     * (initial + every recreate). Field-level so recreatePlayer can
     * also detach it from the old player before release.
     */
    private val playerListener = object : Player.Listener {
        override fun onPlayerError(error: PlaybackException) {
            IptvPlayerPlugin.INSTANCE?.emitError(
                kind = error.errorCodeName,
                message = error.message ?: "playback error",
            )
            if (mode != "live") {
                // VOD: existing behavior — finish so caller can re-
                // acquire with a fresh URL (signed-token expiry, etc).
                releaseReason = "error"
                finish()
                return
            }

            // Audio-error tolerance: when the Codec2 software AAC
            // decoder (c2.android.aac.decoder) OOMs under software
            // video decode memory pressure, ExoPlayer reports
            // ERROR_CODE_DECODING_FAILED with an
            // ``ExoPlaybackException`` whose rendererName is
            // "MediaCodecAudioRenderer". recreatePlayer-ing into the
            // same codec instantly hits the same OOM (observed 2026-05-28
            // ~15:26 device time — every channel start failing the same
            // way, in-Activity budget exhausting). Graceful degradation:
            // flip ``audioTrackDisabled`` so the next codec init skips
            // the audio renderer entirely, and recreate immediately
            // (without consuming the recovery budget — this is a
            // permanent track-config change, not a retry). The user
            // gets silent live video instead of a blackscreen + kick.
            // The flag is cleared on every channel switch / refresh so
            // each fresh channel re-tries audio cleanly.
            val msg = error.message ?: ""
            val rendererName = (error as? ExoPlaybackException)?.rendererName ?: ""
            val isDecodeFailure =
                error.errorCode == PlaybackException.ERROR_CODE_DECODING_FAILED
            val isAudioRendererError =
                isDecodeFailure &&
                (rendererName.contains("Audio") || msg.contains("AudioRenderer"))
            if (isAudioRendererError && !audioTrackDisabled) {
                audioTrackDisabled = true
                handler.removeCallbacks(localRecoveryRunnable)
                handler.postDelayed(localRecoveryRunnable, LOCAL_RECOVERY_DELAY_MS)
                return
            }
            // VIDEO decode failure = the Pi 4 Codec2/V4L2 bug
            // (c2.android.avc.decoder faulting in dequeueInputBuffer on
            // init, heaviest right after a channel switch). It is
            // RECOVERABLE by a patient release+recreate, so it must NOT
            // hit the fast-fail finish() below — finishing kicks the user
            // out of fullscreen to the rail, which is exactly the
            // reported regression. Route it through the recovery budget
            // with immediate codec release + a longer rebuild gap, and
            // stay in fullscreen; only the budget exhaustion (3 in 60s)
            // gives up.
            val isVideoDecodeFailure = isDecodeFailure && !isAudioRendererError

            // Fast-fail: if a recreatePlayer happened in the very
            // recent past AND it has already errored before reaching
            // STATE_READY, in-place recovery isn't working — either
            // the codec is sustained-broken, the upstream is
            // rate-limiting us into a 458 loop, a PlaylistResetException
            // is repeating because the proxy is stuck on a bad CDN
            // host, or similar. Finish the Activity so LivePage's
            // refetch + ReconnectingState (which shows the backend-
            // provided retry_after_s countdown) becomes visible.
            // EXEMPT video decode failures (see above) — those recover
            // in-place and must not drop fullscreen.
            val sinceRecreate = System.currentTimeMillis() - lastRecreateAtMs
            if (
                !isVideoDecodeFailure &&
                lastRecreateAtMs != 0L &&
                sinceRecreate < RECREATE_GIVEUP_WINDOW_MS &&
                !haveReachedReady
            ) {
                handler.removeCallbacks(localRecoveryRunnable)
                releaseReason = "error"
                finish()
                return
            }

            // Budget check — share the sliding-window budget with
            // attemptStallRecovery so a flapping channel that
            // alternates BUFFERING-stalls with onPlayerErrors can't
            // recover forever. 3 attempts in 60s, then we escalate
            // to JS via finish() and let ReconnectingState take over.
            val now = System.currentTimeMillis()
            if (now - stallRecoveryWindowStart > RECOVERY_WINDOW_MS) {
                stallRecoveryAttempts = 0
                stallRecoveryWindowStart = now
            }
            if (stallRecoveryAttempts >= RECOVERY_BUDGET) {
                IptvPlayerPlugin.INSTANCE?.emitError(
                    kind = "STALL_NETWORK",
                    message = "In-Activity recovery exhausted after onPlayerError",
                )
                releaseReason = "stall_giveup"
                finish()
                return
            }
            stallRecoveryAttempts++

            // Local recovery: rebuild the player in-Activity instead
            // of waiting for the JS-side refresh broadcast. When this
            // fullscreen Activity is on top, the WebView's JavaScript
            // execution is throttled to the point of pausing — we
            // observed 2.7s latency between Activity.emitError and JS
            // console.log of the same event in production logcat,
            // which made every transient ExoPlayer error (e.g.
            // PlaylistResetException) blackscreen the user for 2-3s
            // before recovery could even start. The local path
            // recovers in ~500ms.
            //
            // We still emit the error to JS above for telemetry +
            // the launchFailures fallback. The refreshReceiver
            // debounces any late-arriving JS broadcast against
            // lastRecreateAtMs so it doesn't kill the fresh player.
            handler.removeCallbacks(localRecoveryRunnable)
            if (isVideoDecodeFailure) {
                // Free the faulted decoder NOW so Codec2/V4L2 begins
                // tearing down, THEN rebuild after DECODE_RECOVERY_DELAY_MS.
                // recreatePlayer() finds exoPlayer already null and just
                // builds a fresh one — giving the codec the full gap to
                // release instead of the re-faulting back-to-back rebuild.
                releaseFaultedPlayer()
                handler.postDelayed(localRecoveryRunnable, DECODE_RECOVERY_DELAY_MS)
            } else {
                handler.postDelayed(localRecoveryRunnable, LOCAL_RECOVERY_DELAY_MS)
            }
        }

        override fun onPlaybackStateChanged(state: Int) {
            when (state) {
                Player.STATE_BUFFERING -> {
                    if (mode != "live") return
                    if (!haveReachedReady) return
                    handler.removeCallbacks(stallRecoveryRunnable)
                    handler.postDelayed(stallRecoveryRunnable, STALL_THRESHOLD_MS)
                }
                Player.STATE_READY -> {
                    haveReachedReady = true
                    handler.removeCallbacks(stallRecoveryRunnable)
                    handler.removeCallbacks(coldStartWatchdogRunnable)
                }
                Player.STATE_ENDED -> {
                    handler.removeCallbacks(stallRecoveryRunnable)
                    releaseReason = "ended"
                    finish()
                }
                else -> { /* IDLE — transiently during recovery */ }
            }
        }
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
        val switchFilter = IntentFilter(ACTION_SWITCH_SOURCE)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(switchSourceReceiver, switchFilter, Context.RECEIVER_NOT_EXPORTED)
        } else {
            @Suppress("UnspecifiedRegisterReceiverFlag")
            registerReceiver(switchSourceReceiver, switchFilter)
        }
        val refreshFilter = IntentFilter(ACTION_REFRESH)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(refreshReceiver, refreshFilter, Context.RECEIVER_NOT_EXPORTED)
        } else {
            @Suppress("UnspecifiedRegisterReceiverFlag")
            registerReceiver(refreshReceiver, refreshFilter)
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
        handler.removeCallbacks(coldStartWatchdogRunnable)
        handler.removeCallbacks(localRecoveryRunnable)
        try {
            unregisterReceiver(stopReceiver)
        } catch (_: IllegalArgumentException) {
            // Already unregistered — ignore.
        }
        try {
            unregisterReceiver(switchSourceReceiver)
        } catch (_: IllegalArgumentException) {
            // Already unregistered — ignore.
        }
        try {
            unregisterReceiver(refreshReceiver)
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

/**
 * Fail-fast policy for two specific responses from OUR proxy that
 * ExoPlayer would otherwise absorb behind 20-30s of internal retry.
 *
 * Background:
 * ExoPlayer's [DefaultLoadErrorHandlingPolicy], wrapped by
 * [DefaultHlsPlaylistTracker], treats every HTTP error as a candidate
 * for retry. For playlist loads (HLS m3u8 refresh) it retries with
 * exponential backoff (~1s, 2s, 5s, 5s, 5s) before finally emitting
 * onPlayerError to the listener chain. During that ~20-30s window
 * the Activity sits with the last decoded frame frozen on screen and
 * the JS recovery chain gets ZERO signal — no recovery UI, no
 * countdown, no Reconnecting state. The user reads that as
 * "the app broke."
 *
 * Two responses from our backend are KNOWN-UNRECOVERABLE-by-retry
 * and should surface to onPlayerError within the same network
 * turnaround so the v35 RECREATE_GIVEUP_WINDOW_MS fast-fail and the
 * WebView's `ReconnectingState` UI can take over:
 *
 *   • HTTP 409 — circuit-breaker open. Backend is deliberately
 *     short-circuiting to give the provider's per-account session
 *     counter time to decay. Retrying just keeps making the user
 *     stare at a frozen frame instead of seeing the live
 *     `retry_after_s` countdown the backend already handed us.
 *
 *   • HTTP 404 on a PLAYLIST load — backend returns 404 with code
 *     IPTV_CHANNEL_MISSING when the provider sent the 162-byte
 *     "black.ts" placeholder (= channel offline at the source).
 *     The content owner has stopped streaming; no provider-side
 *     retry will bring it back. The LivePage code treats
 *     IPTV_CHANNEL_MISSING as non-retryable and shows ErrorState
 *     ("This channel is currently offline"), but only AFTER the
 *     player surfaces the error. We want that to happen in <1s,
 *     not after 20s of doomed retries.
 *
 * 404 fail-fast is restricted to playlist data (DATA_TYPE_MANIFEST)
 * because segment 404s mean a different thing — a CDN edge can
 * transiently miss a segment and a retry can hit a different node
 * that has it. So segment 404s keep the default exponential-backoff
 * retry. Only manifest/playlist 404s short-circuit.
 *
 * Every other error class is delegated to the default policy —
 * transient network blips, 5xx upstream, segment 410 (signed-token
 * expiry, which the segment proxy uses to drive token refresh), all
 * keep their existing retry semantics.
 */
@OptIn(UnstableApi::class)
private class FailFastOnConflictLoadErrorHandlingPolicy : DefaultLoadErrorHandlingPolicy() {
    override fun getRetryDelayMsFor(loadErrorInfo: LoadErrorHandlingPolicy.LoadErrorInfo): Long {
        val cause = loadErrorInfo.exception
        if (cause is HttpDataSource.InvalidResponseCodeException) {
            val code = cause.responseCode
            // 409 anywhere from our proxy = circuit-open. Never useful
            // to retry — the entire point of the circuit is to NOT
            // make upstream calls until the per-account session
            // counter at the provider has decayed.
            //
            // History note (v49 revert): v47 tried to honor a
            // Retry-After header here to wait silently in BUFFERING
            // state instead of fast-failing. The theory was "wait
            // out the cooldown invisibly." In practice, with
            // `getMinimumLoadableRetryCount=8` × 30s/retry = up to
            // ~240s of silent buffering before LivePage could even
            // know to show the Reconnecting countdown. User correctly
            // preferred the explicit countdown UI (visible signal +
            // honest "wait 28s, retrying") to silent buffering on a
            // frozen frame. Reverted to fast-fail.
            if (code == 409) return C.TIME_UNSET
            // 404 on a PLAYLIST = channel-genuinely-offline at the
            // provider (IPTV_CHANNEL_MISSING). LivePage will show
            // ErrorState as soon as the player surfaces the error;
            // retrying just delays the user-visible signal by ~20s.
            // Segment 404s are NOT caught here (default retry) —
            // those can be transient CDN edge misses worth retrying.
            if (code == 404 &&
                loadErrorInfo.mediaLoadData.dataType == C.DATA_TYPE_MANIFEST
            ) {
                return C.TIME_UNSET
            }
        }
        return super.getRetryDelayMsFor(loadErrorInfo)
    }
}

/**
 * RenderersFactory that forces a FULL video-codec re-initialization
 * whenever ExoPlayer would otherwise reconfigure the codec IN PLACE for
 * a format change.
 *
 * Why this exists — the Pi 4 / LineageOS rpi4_tv V4L2 decoder wedge:
 * When a live HLS feed changes resolution or H.264 profile mid-stream
 * (e.g. 1280x720 High → 960x540 Baseline at a content/ad boundary —
 * extremely common on IPTV), ExoPlayer's default is to keep the same
 * MediaCodec and reconfigure it (REUSE_RESULT_YES_WITH_RECONFIGURATION).
 * On the Pi 4's `c2.v4l2.avc.decoder` (kernel `bcm2835-codec`) that
 * in-place reconfigure issues a `vidioc_s_fmt` against a still-busy
 * capture queue, which fails:
 *
 *     E V4L2Decoder: Failed to find supported pixel format
 *     E V4L2Decoder: Set state Decoding => Error
 *     E bcm2835-codec: vidioc_s_fmt queue busy
 *     E CCodec: Component "c2.v4l2.avc.decoder" returned error: 0xe
 *
 * The V4L2 device enters an Error state it can't leave; the whole codec
 * subsystem wedges and even a full ExoPlayer recreate can't recover it
 * (a fresh MediaCodec binds to the same wedged V4L2 device node). Seen
 * 2026-05-26 ~18:10 device time: a ~2h stream died on a 720p→540p switch,
 * in-Activity recovery exhausted, stall_giveup → user sees a blackscreen.
 *
 * The fix: when ExoPlayer's reuse evaluation says
 * "YES_WITH_RECONFIGURATION", downgrade it to REUSE_RESULT_NO so the
 * codec is fully released and re-inited instead. A fresh codec runs
 * `vidioc_s_fmt` against a clean queue, which the hardware handles
 * correctly. Cost: a ~100-200ms re-init blip at the format boundary,
 * invisible next to a permanent wedge. FLUSH and WITHOUT_RECONFIGURATION
 * reuse paths are left untouched — they don't re-run `vidioc_s_fmt` with
 * new dimensions, so they're safe and stay efficient.
 *
 * Extension (software) video renderers are intentionally omitted — every
 * stream in this app is hardware-decodable H.264/H.265, and the Pi 4
 * can't software-decode HD anyway.
 */
@OptIn(UnstableApi::class)
private class Pi4FormatChangeSafeRenderersFactory(
    context: Context,
) : DefaultRenderersFactory(context) {
    override fun buildVideoRenderers(
        context: Context,
        extensionRendererMode: Int,
        mediaCodecSelector: MediaCodecSelector,
        enableDecoderFallback: Boolean,
        eventHandler: android.os.Handler,
        eventListener: VideoRendererEventListener,
        allowedVideoJoiningTimeMs: Long,
        out: ArrayList<Renderer>,
    ) {
        out.add(
            object : MediaCodecVideoRenderer(
                context,
                getCodecAdapterFactory(),
                mediaCodecSelector,
                allowedVideoJoiningTimeMs,
                enableDecoderFallback,
                eventHandler,
                eventListener,
                // DefaultRenderersFactory's default max-dropped-frames-
                // to-notify threshold.
                50,
            ) {
                override fun canReuseCodec(
                    codecInfo: MediaCodecInfo,
                    oldFormat: Format,
                    newFormat: Format,
                ): DecoderReuseEvaluation {
                    val base = super.canReuseCodec(codecInfo, oldFormat, newFormat)
                    // Only force full reinit for the buggy HARDWARE decoder
                    // (the init-time fallback path). Software decoders
                    // reconfigure cleanly, so leave their efficient reuse
                    // verdict intact.
                    if (
                        codecInfo.hardwareAccelerated &&
                        base.result ==
                        DecoderReuseEvaluation.REUSE_RESULT_YES_WITH_RECONFIGURATION
                    ) {
                        return DecoderReuseEvaluation(
                            base.decoderName,
                            oldFormat,
                            newFormat,
                            DecoderReuseEvaluation.REUSE_RESULT_NO,
                            DecoderReuseEvaluation.DISCARD_REASON_WORKAROUND,
                        )
                    }
                    return base
                }

                override fun getMediaFormat(
                    format: Format,
                    codecMimeType: String,
                    codecMaxValues: CodecMaxValues,
                    codecOperatingRate: Float,
                    deviceNeedsNoPostProcessWorkaround: Boolean,
                    tunnelingAudioSessionId: Int,
                ): AndroidMediaFormat {
                    val mf = super.getMediaFormat(
                        format,
                        codecMimeType,
                        codecMaxValues,
                        codecOperatingRate,
                        deviceNeedsNoPostProcessWorkaround,
                        tunnelingAudioSessionId,
                    )
                    // Cap MAX_INPUT_SIZE for the software video decoder
                    // so it doesn't grab the Pi 4's entire Codec2 linear
                    // allocator at configure time, starving the AAC
                    // decoder that allocates next.
                    //
                    // Failure pattern this fixes: c2.android.avc.decoder
                    // allocates ~12 input buffers sized to the worst-case
                    // 720p IDR frame (media3's CodecMaxValues sizes them
                    // generously, often 1-2 MB each). That reserves
                    // ~12-24 MB of Codec2 LINEAR memory before AAC even
                    // tries to init. c2.android.aac.decoder then creates
                    // its block pools successfully but its FIRST WORK
                    // ITEM (~32 KB allocation) fails with C2_NO_MEMORY
                    // (err 0xc/12), throwing
                    // `MediaCodecAudioRenderer error` ~50ms later. Every
                    // channel start hit this; observed 2026-05-28
                    // ~15:40 device time.
                    //
                    // 512 KB is well above worst-case compressed 720p
                    // IDR (~200 KB observed empirically) — generous
                    // headroom — but small enough that the 12-buffer
                    // pool drops to ~6 MB and the AAC decoder has its
                    // ~32 KB to allocate. The audio-disable fallback
                    // (audioTrackDisabled flag) stays in place as a
                    // safety net in case this still isn't enough on
                    // some channel.
                    mf.setInteger(
                        AndroidMediaFormat.KEY_MAX_INPUT_SIZE,
                        512 * 1024,
                    )
                    return mf
                }
            }
        )
    }
}

/**
 * MediaCodecSelector that prefers SOFTWARE video decoders over hardware
 * ones. Used for the LIVE IPTV path (see buildAndPreparePlayer).
 *
 * The Pi 4 hardware AVC decoder (`c2.v4l2.avc.decoder`) is unfit for
 * streams that change resolution mid-playback — it wedges on the
 * `vidioc_s_fmt` the driver issues at a format boundary and never
 * recovers (see Pi4FormatChangeSafeRenderersFactory docstring). Google's
 * software decoder (`c2.android.avc.decoder`) handles dynamic resolution
 * changes correctly, so for live we sort software decoders first.
 *
 * We DON'T strip the hardware decoder entirely — it stays at the end of
 * the list as an init-time fallback (ExoPlayer's enableDecoderFallback).
 * In practice software AVC init never fails, so the hardware decoder is
 * effectively unused for live. Stable-sort keeps the platform's relative
 * ordering within each group.
 */
@OptIn(UnstableApi::class)
private val LIVE_SOFTWARE_PREFERRED_CODEC_SELECTOR = MediaCodecSelector {
    mimeType, requiresSecureDecoder, requiresTunnelingDecoder ->
    val infos = MediaCodecUtil.getDecoderInfos(
        mimeType, requiresSecureDecoder, requiresTunnelingDecoder
    )
    // hardwareAccelerated == false sorts before true → software first.
    infos.sortedBy { it.hardwareAccelerated }
}
