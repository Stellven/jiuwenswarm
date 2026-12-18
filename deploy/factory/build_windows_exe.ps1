param(
    [string]$Python = "python",
    [switch]$SkipFrontendBuild
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "../..")).Path
$Frontend = "jiuwenswarm/channels/web/frontend"

Push-Location $RepoRoot
try {
    if (-not $SkipFrontendBuild) {
        Push-Location $Frontend
        try {
            npm.cmd ci
            if ($LASTEXITCODE -ne 0) { throw "npm ci failed" }
            npm.cmd run build
            if ($LASTEXITCODE -ne 0) { throw "Frontend build failed" }
        } finally {
            Pop-Location
        }
    }
    if (-not (Test-Path "$Frontend/dist/index.html" -PathType Leaf)) {
        throw "The frontend dist/index.html is missing"
    }

    $BundleArgs = @(
        "--noconfirm", "--onefile", "--console",
        "--name", "FactoryCockpit",
        "--paths", $RepoRoot,
        "--hidden-import", "uvicorn.logging",
        "--hidden-import", "uvicorn.loops.asyncio",
        "--hidden-import", "uvicorn.protocols.http.h11_impl",
        "--hidden-import", "uvicorn.lifespan.on",
        "--hidden-import", "webview.platforms.edgechromium",
        "--hidden-import", "webview.platforms.winforms",
        "--collect-data", "webview",
        "--add-data", "${Frontend}/dist:$Frontend/dist"
    )
    foreach ($Directory in @("ccs", "capability_capsules", "schemas")) {
        $Relative = "jiuwenswarm/factory/$Directory"
        $BundleArgs += @("--add-data", "${Relative}:$Relative")
    }
    $Catalog = "system-ontology/compiler/references/pack-catalog.json"
    if (Test-Path $Catalog -PathType Leaf) {
        $BundleArgs += @("--add-data", "${Catalog}:system-ontology/compiler/references")
    }
    & $Python -m PyInstaller @BundleArgs "deploy/factory/cockpit_desktop.py"
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
    Write-Host "Built dist/FactoryCockpit.exe"
} finally {
    Pop-Location
}
