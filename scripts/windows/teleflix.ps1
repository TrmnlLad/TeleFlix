<#
.SYNOPSIS
  TeleFlix on Windows with an NVIDIA GPU (Docker Desktop + WSL2).

.EXAMPLE
  .\scripts\windows\teleflix.ps1 doctor            # is everything ready for NVENC?
  .\scripts\windows\teleflix.ps1 up-gpu            # run TeleFlix on this GPU -> http://localhost:8080
  .\scripts\windows\teleflix.ps1 worker -Controller 192.168.0.226
                                                   # lend this GPU to the TeleFlix on that machine
  .\scripts\windows\teleflix.ps1 bench             # CPU vs GPU benchmark inside the container
  .\scripts\windows\teleflix.ps1 bench-native      # same benchmark on bare-metal Windows
  .\scripts\windows\teleflix.ps1 down
#>
param(
  [Parameter(Position = 0)]
  [ValidateSet('doctor', 'up', 'up-gpu', 'worker', 'observability', 'bench', 'bench-native', 'logs', 'down')]
  [string]$Command = 'doctor',
  # The controller's LAN IP (the TeleFlix that will borrow this GPU).
  [string]$Controller = '',
  [int]$ControllerPort = 8001
)

$ErrorActionPreference = 'Stop'
$Root = Resolve-Path (Join-Path $PSScriptRoot '..\..')
Set-Location $Root
$Gpu = @('-f', 'docker-compose.yml', '-f', 'docker-compose.gpu.yml')
$Worker = $Gpu + @('-f', 'docker-compose.worker.yml')

function Say($msg, $color = 'Gray') { Write-Host $msg -ForegroundColor $color }
function Ok($msg) { Say "  [ok]   $msg" 'Green' }
function Bad($msg) { Say "  [fail] $msg" 'Red' }
function Warn($msg) { Say "  [warn] $msg" 'Yellow' }

# Windows PowerShell 5.1 turns every stderr line of a native command into an
# error record once stderr is redirected (2>&1, 2>$null), and with 'Stop' that
# aborts the script, e.g. on docker's "Unable to find image ... locally" while
# it pulls. Run such commands with 'Continue' and judge them by $LASTEXITCODE.
function Invoke-Native([scriptblock]$Block) {
  $ErrorActionPreference = 'Continue'
  & $Block
}

function Get-EnvValue([string]$key) {
  if (-not (Test-Path .env)) { return '' }
  $line = Get-Content .env | Where-Object { $_ -match "^$key=" } | Select-Object -First 1
  if ($line) { return ($line -split '=', 2)[1].Trim() } else { return '' }
}

function Set-EnvValue([string]$key, [string]$value) {
  $lines = if (Test-Path .env) { @(Get-Content .env) } else { @() }
  $found = $false
  $lines = $lines | ForEach-Object {
    if ($_ -match "^$key=") { $found = $true; "$key=$value" } else { $_ }
  }
  if (-not $found) { $lines += "$key=$value" }
  Set-Content -Path .env -Value $lines -Encoding utf8
}

function Ensure-Env {
  if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
    Say 'Created .env from .env.example.' 'Yellow'
  }
  if (-not (Get-EnvValue 'TMDB_API_KEY')) {
    $token = Read-Host 'TMDB API Read Access Token (https://www.themoviedb.org/settings/api)'
    if (-not $token) { throw 'A TMDB token is required.' }
    Set-EnvValue 'TMDB_API_KEY' $token
  }
}

function Get-LanIPs {
  Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.IPAddress -notmatch '^(127\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.)' -and $_.PrefixOrigin -ne 'WellKnown' } |
    Select-Object -ExpandProperty IPAddress
}

function Doctor {
  Say "`nTeleFlix GPU doctor" 'Cyan'
  $ready = $true
  if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    $gpu = (& nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader) -join '; '
    Ok "NVIDIA driver: $gpu"
  } else { Bad 'nvidia-smi not found. Install the current NVIDIA driver.'; $ready = $false }

  if (Get-Command docker -ErrorAction SilentlyContinue) {
    try {
      $os = docker info --format '{{.OperatingSystem}} / {{.KernelVersion}}' 2>$null
      if ($LASTEXITCODE -ne 0) { throw 'not running' }
      Ok "Docker: $os"
    } catch { Bad 'Docker Desktop is installed but not running.'; $ready = $false }
  } else { Bad 'Docker Desktop not found: https://docs.docker.com/desktop/setup/install/windows-install/'; $ready = $false }

  if ($ready) {
    Say '  ...  testing GPU access from a container (first run downloads ~100 MB)'
    Invoke-Native { docker run --rm --gpus all nvidia/cuda:12.6.3-base-ubuntu24.04 nvidia-smi --query-gpu=name --format=csv,noheader 2>&1 | Out-Null }
    if ($LASTEXITCODE -eq 0) { Ok 'Containers can see the GPU.' }
    else { Bad 'Containers cannot see the GPU: enable the WSL2 backend in Docker Desktop and update the driver.'; $ready = $false }
  }

  if (Test-Path .env) {
    if (Get-EnvValue 'TMDB_API_KEY') { Ok '.env has a TMDB token.' } else { Warn '.env has no TMDB_API_KEY yet (up/up-gpu will ask).' }
  } else { Warn 'No .env yet (up/up-gpu will create it).' }

  $ips = @(Get-LanIPs)
  if ($ips) { Ok ("LAN address(es): " + ($ips -join ', ')) }
  $running = Invoke-Native { docker compose ps --services --status running 2>$null }
  if ($running -match 'backend') {
    Say "`n  Encoders inside the running backend:" 'Cyan'
    Invoke-Native { docker compose exec -T backend python -c "from app.transcode.capabilities import probe, find_ffmpeg; c=probe(find_ffmpeg()); [print('   ', ('OK  ' if e.working else '--  ') + e.name.ljust(18), 'zero-copy CUDA' if e.cuda_filters else '', (e.error or '')[:90]) for e in c.encoders if e.compiled]" }
  }
  if ($ready) { Say "`nReady. Next: .\scripts\windows\teleflix.ps1 up-gpu" 'Green' }
}

switch ($Command) {
  'doctor' { Doctor }
  'up' { Ensure-Env; docker compose up -d --build; Say 'TeleFlix -> http://localhost:8080' 'Green' }
  'up-gpu' {
    Ensure-Env
    docker compose @Gpu up -d --build
    Say 'TeleFlix (GPU) -> http://localhost:8080   GPU Lab -> http://localhost:8080/lab' 'Green'
  }
  'worker' {
    Ensure-Env
    $token = Get-EnvValue 'TRANSCODE_WORKER_TOKEN'
    if (-not $token) {
      $bytes = New-Object byte[] 24
      [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
      $token = -join ($bytes | ForEach-Object { $_.ToString('x2') })
      Set-EnvValue 'TRANSCODE_WORKER_TOKEN' $token
      Say 'Generated a worker token in .env.' 'Yellow'
    }
    if ($Controller) { Set-EnvValue 'TRANSCODE_ALLOWED_HOSTS' $Controller }
    $port = Get-EnvValue 'TELEFLIX_WORKER_PORT'; if (-not $port) { $port = '8001' }
    docker compose @Worker up -d --build
    $ip = @(Get-LanIPs)[0]
    Say "`nThis PC now lends its GPU on http://${ip}:$port" 'Green'
    Say 'If Windows Firewall blocks it, run once in an admin PowerShell:' 'Yellow'
    Say "  New-NetFirewallRule -DisplayName 'TeleFlix GPU worker' -Direction Inbound -Protocol TCP -LocalPort $port -Action Allow -Profile Private"
    Say "`nOn the controller (the TeleFlix that borrows this GPU), add to its .env:" 'Cyan'
    Say "  TRANSCODE_REMOTE_WORKER=http://${ip}:$port"
    Say "  TRANSCODE_REMOTE_TOKEN=$token"
    Say "  TRANSCODE_REMOTE_NAME=$((& nvidia-smi --query-gpu=name --format=csv,noheader) -replace 'NVIDIA ','' | Select-Object -First 1)"
    if ($Controller) { Say "  TRANSCODE_PUBLIC_BASE=http://${Controller}:$ControllerPort" }
  }
  'observability' { Ensure-Env; docker compose @Gpu --profile observability up -d; Say 'Grafana -> http://localhost:3000' 'Green' }
  'bench' {
    docker compose exec backend python -m app.transcode.bench
    Say "`nReport: docker compose cp backend:/data/benchmarks/latest.md .\bench-latest.md" 'Cyan'
  }
  'bench-native' {
    # Bare-metal numbers: no WSL2 VM between ffmpeg and the CPU.
    if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
      throw 'ffmpeg not on PATH. Install a build with NVENC: winget install Gyan.FFmpeg (then reopen the terminal).'
    }
    # Windows PowerShell 5.1 has no `??`, so spell it out.
    $py = Get-Command py -ErrorAction SilentlyContinue
    if (-not $py) { $py = Get-Command python -ErrorAction SilentlyContinue }
    if (-not $py) { throw 'Python 3.10+ not found: winget install Python.Python.3.12' }
    & $py.Source -m pip install --quiet --disable-pip-version-check psutil
    & $py.Source backend\app\transcode\bench.py --report-dir bench-results
    if ($LASTEXITCODE -ne 0) { throw "The benchmark failed (exit $LASTEXITCODE); see the output above." }
    Say "`nReport: $Root\bench-results\latest.md" 'Cyan'
  }
  'logs' { docker compose logs -f --tail=100 }
  'down' { docker compose --profile observability down }
}
