param(
    [string]$Python,
    [switch]$BuildExe
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonArgs = @()
if (-not $Python) {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $Python = "py.exe"
        $PythonArgs = @("-3")
    } else {
        $Python = "python.exe"
    }
}
if (-not (Get-Command $Python -ErrorAction SilentlyContinue)) {
    throw "Install Python 3.11 or newer, or pass -Python with its executable path."
}
& $Python @PythonArgs -c "import sys; sys.exit(sys.version_info < (3, 11))"
if ($LASTEXITCODE -ne 0) { throw "Python 3.11 or newer is required. Use -Python to select it." }

$Frontend = Join-Path $RepoRoot "jiuwenswarm/channels/web/frontend"
if (-not (Test-Path (Join-Path $Frontend "dist/index.html") -PathType Leaf)) {
    if (-not (Get-Command node.exe -ErrorAction SilentlyContinue)) {
        throw "Install Node.js and npm, or use a checkout with a prebuilt frontend dist/."
    }
    Push-Location $Frontend
    try {
        if (-not (Test-Path "node_modules/vite/bin/vite.js" -PathType Leaf)) {
            npm.cmd ci
            if ($LASTEXITCODE -ne 0) { throw "npm ci failed" }
        }
        node.exe node_modules/vite/bin/vite.js build
        if ($LASTEXITCODE -ne 0) { throw "Frontend build failed" }
    } finally {
        Pop-Location
    }
}

$Venv = Join-Path $RepoRoot ".venv"
& $Python @PythonArgs -m venv $Venv
if ($LASTEXITCODE -ne 0) { throw "Virtual environment creation failed" }
$VenvPython = Join-Path $Venv "Scripts/python.exe"
& $VenvPython -m pip install -r (Join-Path $RepoRoot "deploy/factory/requirements-cockpit.txt") "pywebview>=5.4,<7"
if ($LASTEXITCODE -ne 0) { throw "Cockpit dependency installation failed" }

$Launcher = Join-Path $Venv "Scripts/factory-cockpit.cmd"
$LauncherContents = @'
@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0..\.."
if errorlevel 1 exit /b 1
"%~dp0python.exe" -m deploy.factory.cockpit_desktop %*
set "status=%errorlevel%"
popd
exit /b %status%
'@
$LauncherContents | Set-Content -LiteralPath $Launcher -Encoding Ascii
Write-Host "Installed $Launcher"
Write-Host "From this checkout run .\.venv\Scripts\factory-cockpit.cmd"

if ($BuildExe) {
    & $VenvPython -m pip install "pyinstaller>=6"
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller installation failed" }
    & (Join-Path $RepoRoot "deploy/factory/build_windows_exe.ps1") -Python $VenvPython -SkipFrontendBuild
}
