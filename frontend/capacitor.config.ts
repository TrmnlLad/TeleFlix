import type { CapacitorConfig } from "@capacitor/cli";

// Capacitor 8 config. The HTTP-vs-HTTPS scheme story for this APK is the
// thing that actually breaks Phase 0 if you get it wrong, so it's documented
// in detail below.
//
// TeleFlix's backend serves plain HTTP on the LAN (port 8001). The WebView's
// origin determines mixed-content + cleartext rules:
//
//   1. `server.androidScheme: "http"` → WebView origin is `http://localhost`
//      → no mixed-content issue when fetching `http://192.168.1.7:8001/...`.
//      THIS IS UNDER `server`, NOT `android`. Putting it under `android` (a
//      common mistake — the v6 spec had it there) silently does nothing in
//      v8 and Capacitor falls back to https://localhost.
//
//   2. `android.allowMixedContent: true` → defense-in-depth in case v8
//      future-restricts androidScheme to https. With this on, even if the
//      page origin ends up https, the WebView won't block http resources.
//
// Plus we have `android/app/src/main/res/xml/network_security_config.xml`
// whitelisting cleartext to localhost / 127.0.0.1 / 192.168.1.7 — required
// independently because Android 9+ blocks all cleartext at the OS level
// regardless of WebView settings.
//
// All three layers must pass for an HTTP backend to work from this APK:
//   (a) WebView same-scheme OR allowMixedContent → no mixed content
//   (b) network_security_config → no OS cleartext block
//   (c) Backend CORS includes the WebView origin → response not blocked
//       post-fetch by the browser
//
// If/when backend moves to HTTPS, drop server.androidScheme, set
// allowMixedContent back to false, and prune the network_security_config.
const config: CapacitorConfig = {
  appId: "us.chato.teleflix",
  appName: "TeleFlix",
  webDir: "dist",
  server: {
    androidScheme: "http",
  },
  android: {
    allowMixedContent: true,
  },
  // For dev with hot-reload over LAN, uncomment server.url pointing at the
  // Mac's LAN IP and Vite port 5174. Production builds leave it unset;
  // bundled dist/ assets are served from http://localhost (per scheme above).
  // server: {
  //   url: "http://192.168.1.7:5174",
  //   cleartext: true,
  //   androidScheme: "http",
  // },
};

export default config;
