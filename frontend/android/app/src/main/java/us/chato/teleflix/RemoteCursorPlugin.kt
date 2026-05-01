package us.chato.teleflix

import android.os.SystemClock
import android.view.MotionEvent
import com.getcapacitor.Plugin
import com.getcapacitor.PluginCall
import com.getcapacitor.PluginMethod
import com.getcapacitor.annotation.CapacitorPlugin

/**
 * Virtual-cursor support for D-pad-only Android TV remotes.
 *
 * The watch page mounts a JS overlay that draws a movable dot and translates
 * D-pad presses into (x, y) updates. When the user presses OK, JS calls
 * [tapAt] with CSS-pixel coordinates relative to the WebView viewport. We
 * convert to device pixels (the WebView dispatch path expects raw pixels)
 * and inject a synthetic touch via `WebView.dispatchTouchEvent`.
 *
 * Why this works for cross-origin iframes (the whole point of this plugin):
 * Same-Origin Policy blocks JS-level event injection into a foreign iframe.
 * But at the OS level, a `MotionEvent` hitting the WebView's surface is
 * routed by Chromium's hit-test to whatever element renders that pixel —
 * including elements inside an embedded cross-origin document. So the
 * VidFast.pro player's settings cog, server-picker, etc. become clickable
 * even though we can't see them from JS.
 */
@CapacitorPlugin(name = "RemoteCursor")
class RemoteCursorPlugin : Plugin() {
    @PluginMethod
    fun tapAt(call: PluginCall) {
        val cssX = call.getDouble("x") ?: run { call.reject("missing x"); return }
        val cssY = call.getDouble("y") ?: run { call.reject("missing y"); return }

        val webView = bridge.webView
        if (webView == null) {
            call.reject("no webView")
            return
        }

        // CSS pixels → device pixels. WebView dispatches touches in raw
        // device-pixel coordinates relative to its top-left, but JS reports
        // CSS pixels; multiply by the display density to bridge the two.
        val density = webView.resources.displayMetrics.density
        val px = (cssX * density).toFloat()
        val py = (cssY * density).toFloat()

        // Down/up pair with a small synthetic dwell. WebView's gesture
        // detector wants a non-zero delta between down/up to register a
        // tap rather than an in-progress press; 50ms is the empirical
        // sweet spot — long enough for Chromium's tap recognizer, short
        // enough that the user doesn't perceive lag.
        val downTime = SystemClock.uptimeMillis()
        val down = MotionEvent.obtain(downTime, downTime, MotionEvent.ACTION_DOWN, px, py, 0)
        val up = MotionEvent.obtain(downTime, downTime + 50, MotionEvent.ACTION_UP, px, py, 0)

        // Marshal to the UI thread — dispatchTouchEvent must run on the
        // thread that owns the WebView's view tree. PluginCall callbacks
        // may arrive on a worker; explicit post is safer than assuming.
        webView.post {
            try {
                webView.dispatchTouchEvent(down)
                webView.dispatchTouchEvent(up)
                call.resolve()
            } catch (e: Exception) {
                call.reject("dispatch failed: ${e.message}")
            } finally {
                down.recycle()
                up.recycle()
            }
        }
    }
}
