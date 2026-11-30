# TeleFlix deploy agent for the Windows GPU box (the Mac has deploy/deployer.py).
#
# Every minute (Task Scheduler) it fetches main with a read-only deploy key,
# fast-forwards this checkout and, when backend/frontend/compose files changed,
# rebuilds the running Docker stack. A failed health check rolls back.
#
#   .\scripts\windows\deploy-agent.ps1 install     # register the scheduled task
#   .\scripts\windows\deploy-agent.ps1 status
#   .\scripts\windows\deploy-agent.ps1 run         # one pass (what the task runs)
#   .\scripts\windows\deploy-agent.ps1 uninstall
#
# State lives in %USERPROFILE%\.teleflix-deploy: deploy_key (+ .pub, added to
# GitHub as a read-only deploy key), known_hosts (GitHub's host key), deploy.log,
# deployed (last good commit). Create a file named PAUSED there to pause.
#
# Main is CI-gated (PRs merge only when green), so this does not re-run tests.
# Written for Windows PowerShell 5.1.

param([ValidateSet("run", "install", "uninstall", "status")][string]$Action = "run")

$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Dir = Join-Path $env:USERPROFILE ".teleflix-deploy"
$Log = Join-Path $Dir "deploy.log"
$State = Join-Path $Dir "deployed"
$Failed = Join-Path $Dir "failed"  # a commit that failed health; not retried
$Key = Join-Path $Dir "deploy_key"
$Known = Join-Path $Dir "known_hosts"
$TaskName = "TeleFlix Deploy"
$Remote = "git@github.com:TrmnlLad/TeleFlix.git"
$BuildPaths = '^(backend/|frontend/|docker-compose[^/]*\.yml$|\.dockerignore$)'
$MaxDeferMin = 30

function Log([string]$m) {
    $line = "$(Get-Date -Format s) $m"
    Add-Content -Path $Log -Value $line -Encoding utf8
    Write-Output $line
}

function Git { & git.exe -C $Repo @args 2>&1 }  # git.exe: PowerShell names ignore case, so plain `git` would call this function

function EnvValue([string]$name, [string]$default = "") {
    $f = Join-Path $Repo ".env"
    if (Test-Path $f) {
        $hit = Select-String -Path $f -Pattern "^$name=" | Select-Object -First 1
        if ($hit) { return $hit.Line.Split("=", 2)[1].Trim() }
    }
    return $default
}

function ComposeArgs {
    # Rebuild exactly what is running now (CPU, GPU and/or worker overrides).
    $files = @()
    try {
        $proj = docker compose ls --all --format json 2>$null | ConvertFrom-Json |
            Where-Object { $_.Name -eq "teleflix" } | Select-Object -First 1
        if ($proj) { $files = $proj.ConfigFiles -split "," }
    } catch { }
    if (-not $files) { $files = @("docker-compose.yml", "docker-compose.gpu.yml", "docker-compose.worker.yml") }
    $out = @("compose", "-p", "teleflix")
    foreach ($f in $files) { $out += @("-f", $f) }
    return $out
}

function Healthy([int]$seconds = 120) {
    $port = EnvValue "TELEFLIX_WORKER_PORT" "8001"
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "http://127.0.0.1:$port/healthz"
            if ($r.StatusCode -eq 200) { return $true }
        } catch { }
        Start-Sleep -Seconds 3
    }
    return $false
}

function ActiveSessions {
    # Don't cut off someone mid-stream: count running transcode sessions.
    $port = EnvValue "TELEFLIX_WORKER_PORT" "8001"
    $token = EnvValue "TRANSCODE_WORKER_TOKEN"
    try {
        $r = Invoke-RestMethod -TimeoutSec 5 -Headers @{ "X-Teleflix-Worker-Token" = $token } `
            "http://127.0.0.1:$port/transcode/sessions"
        return @($r | Where-Object { $_.status -in @("starting", "running") }).Count
    } catch { return 0 }
}

function Rebuild {
    Push-Location $Repo
    try {
        $args_ = (ComposeArgs) + @("up", "-d", "--build", "--remove-orphans")
        $out = & docker @args_ 2>&1
        if ($LASTEXITCODE -ne 0) { Log "docker compose failed: $(($out | Select-Object -Last 5) -join ' | ')"; return $false }
        return (Healthy 180)
    } finally { Pop-Location }
}

function Setup-Git {
    $env:GIT_TERMINAL_PROMPT = "0"
    $k = $Key -replace "\\", "/"
    $kh = $Known -replace "\\", "/"
    $env:GIT_SSH_COMMAND = "ssh -i `"$k`" -o IdentitiesOnly=yes -o BatchMode=yes -o UserKnownHostsFile=`"$kh`" -o StrictHostKeyChecking=yes"
    if (-not ((Git remote) -contains "deploy")) { Git remote add deploy $Remote | Out-Null }
}

function Run-Once {
    New-Item -ItemType Directory -Force $Dir | Out-Null
    if (Test-Path (Join-Path $Dir "PAUSED")) { return }
    $lock = $null
    try { $lock = [IO.File]::Open((Join-Path $Dir "lock"), "OpenOrCreate", "ReadWrite", "None") } catch { return }
    try {
        Setup-Git
        $null = Git fetch -q deploy main
        if ($LASTEXITCODE -ne 0) { Log "fetch failed (network or deploy key)"; return }
        $target = (Git rev-parse deploy/main).Trim()
        $head = (Git rev-parse HEAD).Trim()
        $deployed = if (Test-Path $State) { (Get-Content $State -Raw).Trim() } else { "" }
        if ($head -eq $target -and $deployed -eq $target) { return }
        if ((Test-Path $Failed) -and (Get-Content $Failed -Raw).Trim() -eq $target) { return }

        if ((Git symbolic-ref --short HEAD).Trim() -ne "main") { Log "checkout is not on main; skipping"; return }
        if (Git status --porcelain --untracked-files=no) { Log "tracked files have local edits; skipping"; return }

        $busy = ActiveSessions
        if ($busy -gt 0) {
            $since = Join-Path $Dir "deferred-since"
            if (-not (Test-Path $since)) { Set-Content $since (Get-Date -Format o) }
            $age = ((Get-Date) - [datetime](Get-Content $since -Raw)).TotalMinutes
            if ($age -lt $MaxDeferMin) { Log "deferring $($target.Substring(0,7)): $busy active session(s)"; return }
            Log "deferred $([int]$age) min; deploying anyway"
        }
        Remove-Item (Join-Path $Dir "deferred-since") -ErrorAction SilentlyContinue

        $from = if ($deployed) { $deployed } else { $head }
        if ($head -ne $target) {
            $null = Git merge -q --ff-only deploy/main
            if ($LASTEXITCODE -ne 0) { Log "not a fast-forward to $($target.Substring(0,7)); skipping"; return }
        }
        $changed = if ($deployed) { Git diff --name-only $deployed $target } else { @("(first run)") }
        $needsBuild = (-not $deployed) -or (@($changed | Where-Object { $_ -match $BuildPaths }).Count -gt 0)

        if (-not $needsBuild) {
            Set-Content $State $target
            Log "deployed $($target.Substring(0,7)) (no rebuild needed)"
            return
        }
        Log "deploying $($target.Substring(0,7)): rebuilding the Docker stack"
        if (Rebuild) {
            Set-Content $State $target
            Log "deployed $($target.Substring(0,7)) (stack rebuilt, healthy)"
            return
        }
        Set-Content $Failed $target
        Log "health check failed on $($target.Substring(0,7)); rolling back to $($from.Substring(0,7)) (won't retry this commit)"
        $null = Git reset -q --hard $from
        if (Rebuild) { Log "rolled back to $($from.Substring(0,7))" } else { Log "ROLLBACK ALSO UNHEALTHY: check docker compose logs" }
    } finally {
        if ($lock) { $lock.Close() }
    }
}

function Install {
    New-Item -ItemType Directory -Force $Dir | Out-Null
    if (-not (Test-Path $Key)) {
        Write-Output "Missing $Key. Create it (ssh-keygen -t ed25519 -f `"$Key`" -N `"`"), add $Key.pub to"
        Write-Output "GitHub > TrmnlLad/TeleFlix > Settings > Deploy keys (read-only), then re-run install."
        exit 1
    }
    if (-not (Test-Path $Known)) { Write-Output "Missing $Known (GitHub's ed25519 host key line)."; exit 1 }
    Setup-Git
    # A hidden launcher: powershell.exe -WindowStyle Hidden still flashes a console every minute.
    $vbs = Join-Path $Dir "run-hidden.vbs"
    # VBScript string: every " inside must be doubled. Built with -f, because a
    # '""' inside a "..." subexpression collapses to '"' and breaks the quoting.
    $cmd = 'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{0}" run' -f $PSCommandPath
    $line = 'CreateObject("WScript.Shell").Run "{0}", 0, True' -f ($cmd -replace '"', '""')
    Set-Content -Path $vbs -Encoding ascii -Value $line
    # Prove the launcher works before scheduling it: a broken one would show an
    # error dialog every minute. cscript //B reports errors through the exit
    # code instead of a dialog. This also runs the first deploy pass.
    Write-Output "Testing the launcher (runs one deploy pass; a first install rebuilds the stack)..."
    & cscript.exe //NoLogo //B $vbs
    if ($LASTEXITCODE -ne 0) { Write-Output "Launcher test failed (exit $LASTEXITCODE); task not installed."; exit 1 }
    $action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`""
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
    $logon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1)
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($trigger, $logon) -Settings $settings `
        -Description "Fast-forwards TeleFlix from GitHub main and rebuilds the Docker stack." -Force | Out-Null
    Write-Output "Installed scheduled task '$TaskName' (every minute while you're signed in). Log: $Log"
}

switch ($Action) {
    "run" { Run-Once }
    "install" { Install }
    "uninstall" {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        Write-Output "Removed scheduled task '$TaskName'."
    }
    "status" {
        $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($t) { $i = $t | Get-ScheduledTaskInfo; Write-Output "task: $($t.State), last run $($i.LastRunTime) (result $($i.LastTaskResult))" }
        else { Write-Output "task: not installed" }
        Write-Output "repo: $((Git log --oneline -1) -join '')"
        if (Test-Path $State) { Write-Output "deployed: $((Get-Content $State -Raw).Trim().Substring(0,7))" }
        if (Test-Path $Log) { Get-Content $Log -Tail 5 }
    }
}
