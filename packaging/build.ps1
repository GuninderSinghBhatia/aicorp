<#
.SYNOPSIS
  Builds the AI Corp desktop installer: packaging\dist\AI-Corp-Setup-<version>.exe

.DESCRIPTION
  1. Version from pyproject.toml (or -Version).
  2. Downloads pinned CPython (python-build-standalone) and MinGit into packaging\cache,
     checks SHA-256 against versions.json, refuses a mismatch.
  3. Unpacks them into packaging\build\stage\runtime.
  4. Installs exactly uv.lock's dependencies (plus the desktop extra) and the aicorp wheel
     into the staged Python.
  5. Builds the Rust launcher and copies it in as "AI Corp.exe".
  6. Smoke tests the stage with PATH stripped to System32.
  7. Packs it with Inno Setup.
  Any failure stops the build with a non-zero exit code.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File packaging\build.ps1
  powershell -ExecutionPolicy Bypass -File packaging\build.ps1 -Version 0.1.1 -SkipInstaller
#>
param(
    [string]$Version = "",
    [switch]$SkipInstaller
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'  # Invoke-WebRequest is very slow with the progress bar

$Pkg = $PSScriptRoot
$Repo = Split-Path $Pkg -Parent
$Cache = Join-Path $Pkg 'cache'
$Build = Join-Path $Pkg 'build'
$Stage = Join-Path $Build 'stage'
$Dist = Join-Path $Pkg 'dist'
$Runtime = Join-Path $Stage 'runtime'
$Py = Join-Path $Runtime 'python\python.exe'

function Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

# Run a native command; stop the build if it fails.
function Invoke-Native {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "failed ($LASTEXITCODE): $Exe $($Arguments -join ' ')" }
}

# The build's own Python and pip must not be steered by the build machine.
foreach ($v in 'VIRTUAL_ENV', 'PIP_REQUIRE_VIRTUALENV', 'PYTHONPATH', 'PYTHONHOME') {
    Remove-Item "Env:$v" -ErrorAction SilentlyContinue
}

# ---------------------------------------------------------------- 1. version
if (-not $Version) {
    $m = Select-String -Path (Join-Path $Repo 'pyproject.toml') -Pattern '^version\s*=\s*"([^"]+)"' | Select-Object -First 1
    if (-not $m) { throw 'no version in pyproject.toml' }
    $Version = $m.Matches[0].Groups[1].Value
}
Step "AI Corp $Version"

# ---------------------------------------------------------------- 2. downloads
$pins = Get-Content (Join-Path $Pkg 'versions.json') -Raw | ConvertFrom-Json
New-Item -ItemType Directory -Force $Cache | Out-Null

function Get-Pinned($pin) {
    $file = Join-Path $Cache $pin.file
    if (-not (Test-Path $file)) {
        Step "Downloading $($pin.file)"
        $tmp = "$file.part"
        Invoke-WebRequest -UseBasicParsing -Uri $pin.url -OutFile $tmp
        Move-Item -Force $tmp $file
    }
    $hash = (Get-FileHash -Algorithm SHA256 $file).Hash.ToLowerInvariant()
    if ($hash -ne $pin.sha256.ToLowerInvariant()) {
        Remove-Item -Force $file
        throw "SHA-256 mismatch for $($pin.file): got $hash, versions.json pins $($pin.sha256). The file was deleted."
    }
    Write-Host "    $($pin.file) sha256 ok"
    return $file
}
$pyArchive = Get-Pinned $pins.python
$gitArchive = Get-Pinned $pins.mingit

# ---------------------------------------------------------------- 3. unpack
Step 'Staging the runtime'
if (Test-Path $Build) { Remove-Item -Recurse -Force $Build }
New-Item -ItemType Directory -Force $Runtime | Out-Null
# Windows' own bsdtar unpacks .tar.gz; the archive's top folder is "python".
Invoke-Native "$env:SystemRoot\System32\tar.exe" @('-xzf', $pyArchive, '-C', $Runtime)
if (-not (Test-Path $Py)) { throw "python.exe missing after unpacking $pyArchive" }
Expand-Archive -Path $gitArchive -DestinationPath (Join-Path $Runtime 'git') -Force
if (-not (Test-Path (Join-Path $Runtime 'git\cmd\git.exe'))) { throw 'git.exe missing after unpacking MinGit' }

# ---------------------------------------------------------------- 4. dependencies + aicorp
Step 'Installing the locked dependencies and aicorp'
Push-Location $Repo
try {
    $req = Join-Path $Build 'requirements.txt'
    $wheelDir = Join-Path $Build 'wheel'
    Invoke-Native 'uv' @('export', '--frozen', '--no-dev', '--extra', 'desktop', '--no-hashes', '--no-emit-project', '-o', $req)
    Invoke-Native 'uv' @('build', '--wheel', '-o', $wheelDir)
} finally { Pop-Location }
$wheel = Get-ChildItem (Join-Path $wheelDir 'aicorp-*.whl') | Select-Object -First 1
if (-not $wheel) { throw 'uv build made no aicorp wheel' }

# The office UI, fonts, schema and templates must be in the wheel (the dev server reads the source tree).
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [System.IO.Compression.ZipFile]::OpenRead($wheel.FullName)
try { $names = @($zip.Entries | ForEach-Object { $_.FullName }) } finally { $zip.Dispose() }
foreach ($need in 'aicorp/ui/index.html', 'aicorp/ui/fonts/', 'aicorp/bus/schema.sql', 'aicorp/roles/templates/', 'aicorp/__main__.py') {
    if (-not ($names | Where-Object { $_.StartsWith($need) })) { throw "the wheel is missing $need" }
}

Invoke-Native $Py @('-m', 'pip', 'install', '--isolated', '--disable-pip-version-check', '--no-warn-script-location',
    '--no-deps', '--no-compile', '-r', $req, $wheel.FullName)
Invoke-Native $Py @('-m', 'pip', 'check', '--isolated', '--disable-pip-version-check')

Get-ChildItem -Path $Runtime -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force
Get-ChildItem -Path $Runtime -Recurse -File -Filter '*.pyc' | Remove-Item -Force

# ---------------------------------------------------------------- 5. launcher
Step 'Building the launcher'
Invoke-Native 'cargo' @('build', '--release', '--manifest-path', (Join-Path $Pkg 'launcher\Cargo.toml'))
Copy-Item (Join-Path $Pkg 'launcher\target\release\ai-corp.exe') (Join-Path $Stage 'AI Corp.exe')
Copy-Item (Join-Path $Pkg 'launcher\app.ico') (Join-Path $Stage 'app.ico')
Set-Content -Path (Join-Path $Stage 'VERSION') -Value $Version -Encoding ascii

# ---------------------------------------------------------------- 6. smoke test
Step 'Smoke testing the stage (PATH = System32 only)'
function Start-Bare {
    param([string]$Exe, [string]$Arguments, [hashtable]$Env = @{})
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Exe
    $psi.Arguments = $Arguments
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.EnvironmentVariables['PATH'] = "$env:SystemRoot\System32"
    foreach ($k in 'VIRTUAL_ENV', 'PYTHONPATH', 'PYTHONHOME') { $psi.EnvironmentVariables.Remove($k) }
    $psi.EnvironmentVariables['PYTHONNOUSERSITE'] = '1'
    foreach ($k in $Env.Keys) { $psi.EnvironmentVariables[$k] = $Env[$k] }
    return [System.Diagnostics.Process]::Start($psi)
}

$p = Start-Bare $Py '-m aicorp --help'
$out = $p.StandardOutput.ReadToEnd(); $err = $p.StandardError.ReadToEnd(); $p.WaitForExit()
if ($p.ExitCode -ne 0 -or $out -notmatch 'serve') { throw "python -m aicorp --help failed ($($p.ExitCode)): $err" }

$p = Start-Bare (Join-Path $Runtime 'git\cmd\git.exe') '--version'
$out = $p.StandardOutput.ReadToEnd(); $p.WaitForExit()
if ($p.ExitCode -ne 0) { throw 'bundled git --version failed' }
Write-Host "    $($out.Trim())"

$l = New-Object System.Net.Sockets.TcpListener ([System.Net.IPAddress]::Loopback), 0
$l.Start(); $port = $l.LocalEndpoint.Port; $l.Stop()
$home_ = Join-Path ([System.IO.Path]::GetTempPath()) ("aicorp-smoke-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force $home_ | Out-Null
$srv = Start-Bare $Py "-m aicorp serve --fake --host 127.0.0.1 --port $port" @{ AICORP_HOME = $home_; AICORP_DESKTOP = '1' }
# Drain output so a full pipe never blocks the server.
$null = $srv.StandardOutput.ReadToEndAsync(); $errTask = $srv.StandardError.ReadToEndAsync()
$healthy = $false
try {
    $deadline = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $deadline -and -not $srv.HasExited) {
        try {
            $h = Invoke-RestMethod -TimeoutSec 2 "http://127.0.0.1:$port/api/health"
            if ($h.ok -and $h.desktop) { $healthy = $true; break }
        } catch { Start-Sleep -Milliseconds 250 }
    }
    if ($healthy) {
        $page = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "http://127.0.0.1:$port/"
        if ($page.Content -notmatch '<html') { $healthy = $false; Write-Host '    the office page did not load' }
    }
} finally {
    if (-not $srv.HasExited) { & "$env:SystemRoot\System32\taskkill.exe" /PID $srv.Id /T /F | Out-Null }
    Remove-Item -Recurse -Force $home_ -ErrorAction SilentlyContinue
}
if (-not $healthy) { throw "the staged server did not become healthy: $($errTask.Result)" }
Write-Host '    server healthy, office page served'

if ($SkipInstaller) { Step "Stage ready (installer skipped): $Stage"; exit 0 }

# ---------------------------------------------------------------- 7. installer
Step 'Packing the installer'
$iscc = @(
    (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
    (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'),
    (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $iscc) { throw 'Inno Setup 6 not found: winget install --id JRSoftware.InnoSetup -e' }
New-Item -ItemType Directory -Force $Dist | Out-Null
Invoke-Native $iscc @('/Q', "/DAppVersion=$Version", "/DStageDir=$Stage", "/O$Dist", (Join-Path $Pkg 'installer.iss'))
$setup = Join-Path $Dist "AI-Corp-Setup-$Version.exe"
if (-not (Test-Path $setup)) { throw "Inno Setup made no $setup" }
Step ("Done: {0} ({1:N0} MB)" -f $setup, ((Get-Item $setup).Length / 1MB))
