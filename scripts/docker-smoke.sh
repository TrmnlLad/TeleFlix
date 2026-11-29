#!/usr/bin/env bash
# End-to-end check of the Docker stack, as a first-time user would see it.
# Assumes `docker compose up -d` has been run (CPU only is fine).
set -euo pipefail
BASE="${BASE:-http://localhost:${TELEFLIX_PORT:-8080}}"
pass() { printf '  \033[32m✓\033[0m %s\n' "$1"; }
fail() { printf '  \033[31m✗\033[0m %s\n' "$1"; exit 1; }
json() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

echo "waiting for $BASE ..."
for _ in $(seq 1 90); do curl -fsS "$BASE/healthz" >/dev/null 2>&1 && break; sleep 2; done
curl -fsS "$BASE/healthz" >/dev/null || fail "backend healthy through nginx"
pass "backend healthy through nginx"

curl -fsS "$BASE/" | grep -q '<div id="root"' && pass "web app served" || fail "web app served"
curl -fsS "$BASE/lab" | grep -q '<div id="root"' && pass "SPA route /lab falls back to index.html" || fail "/lab"

[ "$(curl -fsS "$BASE/profiles" | json 'len(d)')" = "0" ] && pass "fresh install has no profiles (first-run wizard)" || fail "fresh install empty"
[ "$(curl -fsS "$BASE/accounts/public" | json 'len(d)')" = "0" ] && pass "no IPTV account step when Live TV is off" || fail "accounts empty"
code=$(curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' \
  -d '{"name":"Smoke Test","avatar_color":"red"}' "$BASE/profiles")
[ "$code" = "201" ] && pass "first profile created with just a name" || fail "create profile ($code)"

caps=$(curl -fsS "$BASE/transcode/capabilities")
echo "$caps" | json "next(e for e in d['encoders'] if e['name']=='libx264')['working']" | grep -q True \
  && pass "libx264 works in the image" || fail "libx264"
echo "$caps" | json "next(e for e in d['encoders'] if e['name']=='h264_nvenc')['compiled']" | grep -q True \
  && pass "image ffmpeg has NVENC compiled in ($(echo "$caps" | json 'd["ffmpeg_version"]'))" || fail "NVENC compiled in"

sess=$(curl -fsS -H 'Content-Type: application/json' \
  -d '{"encoder":"cpu","ladder":"480p","source":{"kind":"demo","fps":30,"height":480}}' "$BASE/transcode/sessions")
sid=$(echo "$sess" | json 'd["id"]')
[ "$(echo "$sess" | json 'd["status"]')" = "running" ] && pass "CPU transcode session running ($sid)" || fail "session running"
curl -fsS "$BASE/transcode/sessions/$sid/files/master.m3u8" | grep -q EXT-X-STREAM-INF && pass "HLS master playlist through nginx" || fail "master playlist"
seg=$(curl -fsS "$BASE/transcode/sessions/$sid/files/480p/index.m3u8" | grep '\.ts$' | head -1)
bytes=$(curl -fsS "$BASE/transcode/sessions/$sid/files/480p/$seg" | wc -c)
[ "$bytes" -gt 1000 ] && pass "segment served ($seg, $bytes bytes)" || fail "segment"
sleep 2
curl -fsS "$BASE/metrics" | grep -q 'teleflix_transcode_sessions{encoder="libx264"}' && pass "Prometheus metrics exported" || fail "metrics"
curl -fsS -X DELETE "$BASE/transcode/sessions/$sid" >/dev/null && pass "session stopped"

docker compose exec -T backend python -m app.transcode.bench --quick --encoders libx264 >/tmp/bench.log 2>&1 \
  || { cat /tmp/bench.log; fail "quick benchmark"; }
curl -fsS "$BASE/transcode/benchmarks/latest" | json 'd["results"][0]["encoder"]' | grep -q libx264 \
  && pass "benchmark report written and served" || fail "benchmark report"
echo "all good"
