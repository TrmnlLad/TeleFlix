# Observability

`docker compose --profile observability up -d` (or `make observability`) adds:

- **Prometheus** scraping the backend's `/metrics` every 5 s (`prometheus.yml`;
  uncomment the second job to also scrape a remote GPU worker).
- **Grafana** on http://localhost:3000 with the *TeleFlix · GPU transcoding*
  dashboard as the home page (anonymous read-only; admin password from
  `GRAFANA_ADMIN_PASSWORD`).

Metrics exported by the backend:

| Metric | Meaning |
|---|---|
| `teleflix_transcode_sessions{encoder}` | live sessions |
| `teleflix_transcode_fps` / `_speed` / `_dropped_frames{session,encoder}` | per-session progress (speed 1.0 = real time) |
| `teleflix_transcode_process_cpu_percent{session,encoder}` | CPU of each ffmpeg (100 = one core) |
| `teleflix_transcode_sessions_started` / `_failed` | counters per encoder |
| `teleflix_gpu_utilization_percent`, `_encoder_`, `_decoder_utilization_percent` | GPU, NVENC, NVDEC load |
| `teleflix_gpu_memory_used_bytes` / `_total_bytes`, `_temperature_celsius`, `_power_watts` | VRAM, thermals, power |
| `teleflix_host_cpu_percent`, `teleflix_host_cpu_count` | host CPU |

The dashboard JSON (`grafana/dashboards/teleflix.json`) is provisioned from
disk; edits made in the UI are allowed but not saved back.
