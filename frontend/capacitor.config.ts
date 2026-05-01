import type { CapacitorConfig } from "@capacitor/cli";

// Capacitor 8 config. The HTTP-vs-HTTPS scheme story for this APK matters
// because the TeleFlix backend serves plain HTTP on the LAN.
//
//   1. `server.androidScheme: "http"` makes the WebView origin
//      `http://localhost`, so fetching `http://<your-lan-ip>:8001/...` is
//      same-scheme and avoids mixed-content blocks. THIS IS UNDER `server`,
//      NOT `android`. Putting it under `android` (the v6 spec did) silently
//      does nothing in v8 and falls back to https://localhost.
//
//   2. `android.allowMixedContent: true` is defense-in-depth in case v8
//      future-restricts androidScheme to https.
//
// Plus `android/app/src/main/res/xml/network_security_config.xml` whitelists
// cleartext to localhost / 127.0.0.1 / your LAN address — required because
// Android 9+ blocks all cleartext at the OS level regardless of WebView
// settings. Edit that file to add your backend's LAN IP.
//
// All three layers must pass for an HTTP backend to work from the APK:
//   (a) WebView same-scheme OR allowMixedContent → no mixed content
//   (b) network_security_config → no OS cleartext block
//   (c) Backend CORS includes the WebView origin → response not blocked
//
// If your backend moves to HTTPS, drop server.androidScheme, set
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
  // For dev with hot-reload over LAN, uncomment server.url pointing at your
  // dev machine's LAN IP and Vite port. Production builds leave it unset;
  // bundled dist/ assets are served from http://localhost (per scheme above).
  // server: {
  //   url: "http://YOUR-LAN-IP:5173",
  //   cleartext: true,
  //   androidScheme: "http",
  // },
};

export default config;
