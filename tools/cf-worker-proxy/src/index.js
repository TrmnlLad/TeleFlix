// TeleFlix CF Worker forward-proxy.
//
// Routes outbound segment / m3u8 fetches through Cloudflare's edge IPs,
// which netu.tv (and other "anti-DMCA" CDNs) trust implicitly because
// Cloudflare is their own CDN provider. Our backend's datacenter IPs
// get silent-dropped at the TLS layer by these CDNs; CF IPs slip
// through.
//
// Usage from the backend:
//
//   GET  https://teleflix-proxy.<your-handle>.workers.dev/?u=<encoded_url>
//   Headers:
//     X-Referer:  the Referer the upstream CDN expects
//     X-UA:       the User-Agent to forward
//     Range:      pass-through byte-range header
//
// The worker forwards `u` to the upstream with the X-* headers
// rewritten as actual Referer/User-Agent, streams the response back,
// and pass-throughs everything (status, content-type, content-length,
// content-encoding) so HLS/MP4 playback works transparently.
//
// Allowlist is enforced — only known TeleFlix-relevant hosts can be
// proxied so the worker can't be abused as an open proxy.

const ALLOWED_HOSTS = new Set([
  // netu.tv family (waaw / latlat / cfglobalcdn-rewritten chain)
  "cfglobalcdn.com",
  "netu.tv",
  "latlat.xyz",
  "nupload.me",
  "waaw.tv",
  "waaw.to",
  // cuevana / vidfast extracted CDN hosts we've observed
  "ibra.lat",
  "playnixes.com",
  "hglamioz.com",
  "niramirus.com",
  "medixiru.com",
  "playmogo.com",
  "hgplaycdn.com",
  "premilkyway.com",
  "callistanise.com",
  "bysejikuar.com",
  "cloudwindow-route.com",
  // streamwish alias rotations (extend as new ones surface)
  "streamwish.to",
  "swhoi.com",
  "strwish.com",
  "hglink.to",
  // voe rotations
  "voe.sx",
  "voe-network.net",
  "voe-unblock.com",
  // filemoon / vidhide
  "filemoon.sx",
  "filemoon.to",
  "vidhide.com",
  "vidhidepre.com",
  "vidhidefree.com",
  "filelions.to",
  // doodstream
  "doodstream.com",
  "dood.la",
  "dood.cx",
  "d000d.com",
]);

function hostAllowed(targetHost) {
  const h = targetHost.toLowerCase();
  if (ALLOWED_HOSTS.has(h)) return true;
  // Subdomain match (e.g. "4fw4gd.cfglobalcdn.com" → "cfglobalcdn.com")
  for (const allowed of ALLOWED_HOSTS) {
    if (h.endsWith("." + allowed)) return true;
  }
  return false;
}

const HOP_BY_HOP = new Set([
  "connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
]);

const DEFAULT_UA =
  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

export default {
  async fetch(request) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("method not allowed", { status: 405 });
    }

    const u = new URL(request.url);
    const target = u.searchParams.get("u");
    if (!target) {
      return new Response(
        "missing ?u= target URL. " +
          "Usage: GET /?u=<encoded_url>  Headers: X-Referer, X-UA, Range",
        { status: 400 },
      );
    }

    let targetUrl;
    try {
      targetUrl = new URL(target);
    } catch (_e) {
      return new Response("invalid u= URL", { status: 400 });
    }

    if (!hostAllowed(targetUrl.hostname)) {
      return new Response(
        `host not allowed: ${targetUrl.hostname}. ` +
          "Add to ALLOWED_HOSTS in src/index.js + redeploy.",
        { status: 403 },
      );
    }

    // Build the upstream request. Strip CF-Worker-specific headers and
    // synthesize the Referer/UA the CDN expects from X-* meta headers.
    const fwdHeaders = new Headers();
    fwdHeaders.set("User-Agent", request.headers.get("X-UA") || DEFAULT_UA);
    fwdHeaders.set(
      "Referer",
      request.headers.get("X-Referer") || `https://${targetUrl.hostname}/`,
    );
    fwdHeaders.set("Accept", "*/*");
    fwdHeaders.set("Accept-Language", "es-419,es;q=0.9,en;q=0.8");

    // Pass-through Range (essential for segment byte-ranges + HLS).
    const range = request.headers.get("range");
    if (range) fwdHeaders.set("Range", range);

    // Optional cookie forwarding — some providers gate on cf_clearance
    // or per-session tokens collected during extraction.
    const cookie = request.headers.get("X-Cookie");
    if (cookie) fwdHeaders.set("Cookie", cookie);

    let upstream;
    try {
      upstream = await fetch(targetUrl.toString(), {
        method: request.method,
        headers: fwdHeaders,
        // Don't follow redirects ourselves — let the caller see them.
        // The caller can re-invoke us with the redirected URL.
        redirect: "follow",
      });
    } catch (e) {
      return new Response(
        `upstream fetch failed: ${e && e.message ? e.message : e}`,
        { status: 502 },
      );
    }

    // Mirror response headers, dropping hop-by-hop ones.
    const respHeaders = new Headers();
    for (const [k, v] of upstream.headers) {
      if (HOP_BY_HOP.has(k.toLowerCase())) continue;
      respHeaders.set(k, v);
    }
    // CORS so frontend can play directly if it ever wants to.
    respHeaders.set("Access-Control-Allow-Origin", "*");
    respHeaders.set(
      "Access-Control-Expose-Headers",
      "Content-Type, Content-Length, Content-Range, Accept-Ranges",
    );

    return new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: respHeaders,
    });
  },
};
