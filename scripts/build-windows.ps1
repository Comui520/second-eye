[CmdletBinding()]
param(
    [string]$BrowserRoot,
    [string]$MediaToolsRoot,
    [string]$InnoCompiler,
    [string]$OutputRoot,
    [switch]$SkipInstaller,
    [switch]$SkipSmokeTest
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if (-not $OutputRoot) { $OutputRoot = Join-Path $projectRoot 'dist\windows' }
$OutputRoot = [System.IO.Path]::GetFullPath($OutputRoot)
if ($MediaToolsRoot) {
    $MediaToolsRoot = (Resolve-Path -LiteralPath $MediaToolsRoot).Path
    foreach ($tool in @('ffmpeg.exe', 'ffprobe.exe')) {
        if (-not (Test-Path -LiteralPath (Join-Path $MediaToolsRoot "bin\$tool"))) {
            throw "MediaToolsRoot must contain bin\$tool and its required DLLs."
        }
    }
    if (-not (Get-ChildItem -LiteralPath $MediaToolsRoot -File -Recurse | Where-Object { $_.Name -match 'LICENSE|COPYING' })) {
        throw 'MediaToolsRoot must include the redistributed FFmpeg license.'
    }
}
if (-not $SkipInstaller) {
    if (-not $InnoCompiler) {
        $compilerCommand = Get-Command ISCC.exe -ErrorAction SilentlyContinue
        if ($compilerCommand) { $InnoCompiler = $compilerCommand.Source }
    }
    if (-not $InnoCompiler) {
        $candidate = Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'
        if (Test-Path -LiteralPath $candidate) { $InnoCompiler = $candidate }
    }
    if (-not $InnoCompiler -or -not (Test-Path -LiteralPath $InnoCompiler)) {
        throw 'Inno Setup compiler missing. Supply -InnoCompiler or use -SkipInstaller for a portable-only build.'
    }
    $InnoCompiler = (Resolve-Path -LiteralPath $InnoCompiler).Path
}
$uv = (Get-Command uv -ErrorAction Stop).Source
New-Item -ItemType Directory -Path $OutputRoot -Force | Out-Null

Push-Location $projectRoot
$previousBrowserRoot = $env:SECOND_EYE_BROWSER_ROOT
$previousMediaRoot = $env:SECOND_EYE_MEDIA_TOOLS_ROOT
$previousPlaywrightRoot = $env:PLAYWRIGHT_BROWSERS_PATH
try {
    $version = & $uv run --locked --extra jev --python 3.11 python -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])'
    if ($LASTEXITCODE -ne 0) { throw 'Cannot read the project version.' }
    $version = ($version | Select-Object -Last 1).Trim()
    if ($version -notmatch '^\d+\.\d+\.\d+$') { throw "Unsupported version $version" }
    if (-not $MediaToolsRoot) {
        $MediaToolsRoot = Join-Path $projectRoot 'build\windows-media-tools'
        Write-Host 'Preparing pinned FFmpeg/ffprobe for the Windows distribution...'
        & $uv run --locked --extra jev --python 3.11 python -m goodprice.media.tools `
            --platform windows-x86_64 --destination $MediaToolsRoot `
            --cache (Join-Path $projectRoot 'build\media-downloads')
        if ($LASTEXITCODE -ne 0) { throw 'Verified FFmpeg/ffprobe preparation failed; no image-only package will be produced.' }
    }
    $MediaToolsRoot = (Resolve-Path -LiteralPath $MediaToolsRoot).Path
    if (-not $BrowserRoot) {
        $BrowserRoot = Join-Path $projectRoot 'build\windows-browser'
        New-Item -ItemType Directory -Path $BrowserRoot -Force | Out-Null
        $env:PLAYWRIGHT_BROWSERS_PATH = $BrowserRoot
        & $uv run --locked --extra jev --python 3.11 playwright install --no-shell chromium
        if ($LASTEXITCODE -ne 0) { throw 'Playwright Chromium installation failed.' }
    }
    $BrowserRoot = (Resolve-Path -LiteralPath $BrowserRoot).Path
    if (-not (Get-ChildItem -LiteralPath $BrowserRoot -Directory -Filter 'chromium-*')) {
        throw 'BrowserRoot must be a Playwright cache directory containing chromium-*.'
    }
    $env:SECOND_EYE_BROWSER_ROOT = $BrowserRoot
    $env:SECOND_EYE_MEDIA_TOOLS_ROOT = $MediaToolsRoot
    & $uv run --locked --extra jev --python 3.11 --with pyinstaller==6.22.3 python -m PyInstaller `
        --noconfirm --clean --distpath (Join-Path $OutputRoot 'runtime') `
        --workpath (Join-Path $projectRoot 'build\windows-pyinstaller') `
        (Join-Path $projectRoot 'packaging\windows\second-eye.spec')
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed.' }
    $runtimeRoot = Join-Path $OutputRoot 'runtime\SecondEye'
    if (-not $SkipSmokeTest) {
        $smokeRoot = Join-Path $OutputRoot '验收 数据'
        New-Item -ItemType Directory -Path $smokeRoot -Force | Out-Null
        $savedPath = $env:PATH
        try {
            # The executable must find its own Python, browser, Node and FFmpeg.
            $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
            $smokeArguments = '--smoke-test --data-dir "' + $smokeRoot + '"'
            $smoke = Start-Process -FilePath (Join-Path $runtimeRoot 'SecondEye.exe') `
                -ArgumentList $smokeArguments -PassThru -WindowStyle Hidden
            if (-not $smoke.WaitForExit(240000)) {
                Stop-Process -Id $smoke.Id -Force
                throw 'Frozen executable smoke test timed out.'
            }
            if ($smoke.ExitCode -ne 0) {
                $reportPath = Join-Path $smokeRoot 'smoke-result.json'
                if (Test-Path -LiteralPath $reportPath) { Get-Content -LiteralPath $reportPath | Write-Host }
                throw "Frozen executable smoke test failed with exit code $($smoke.ExitCode)."
            }
            $report = Get-Content -LiteralPath (Join-Path $smokeRoot 'smoke-result.json') -Raw | ConvertFrom-Json
            if (-not $report.ffmpeg_available) { throw 'Frozen distribution is missing working FFmpeg/ffprobe.' }
        } finally {
            $env:PATH = $savedPath
        }
    }
    $portablePath = Join-Path $OutputRoot "SecondEye-v$version-windows-x64.zip"
    if (Test-Path -LiteralPath $portablePath) { Remove-Item -LiteralPath $portablePath }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::CreateFromDirectory(
        (Join-Path $OutputRoot 'runtime'), $portablePath,
        [System.IO.Compression.CompressionLevel]::Optimal, $false)
    $artifacts = @($portablePath)
    if (-not $SkipInstaller) {
        & $InnoCompiler "/DAppVersion=$version" "/DSourceDir=$runtimeRoot" "/DOutputDir=$OutputRoot" `
            (Join-Path $projectRoot 'packaging\windows\second-eye.iss')
        if ($LASTEXITCODE -ne 0) { throw 'Inno Setup compilation failed.' }
        $artifacts += Join-Path $OutputRoot "SecondEye-v$version-windows-x64-setup.exe"
    }
    $checksums = foreach ($artifact in $artifacts) {
        $hash = (Get-FileHash -LiteralPath $artifact -Algorithm SHA256).Hash.ToLowerInvariant()
        "$hash  $([System.IO.Path]::GetFileName($artifact))"
    }
    [System.IO.File]::WriteAllLines((Join-Path $OutputRoot 'SHA256SUMS.txt'), $checksums, [System.Text.UTF8Encoding]::new($false))
    Write-Host "Windows artifacts created in $OutputRoot"
} finally {
    $env:SECOND_EYE_BROWSER_ROOT = $previousBrowserRoot
    $env:SECOND_EYE_MEDIA_TOOLS_ROOT = $previousMediaRoot
    $env:PLAYWRIGHT_BROWSERS_PATH = $previousPlaywrightRoot
    Pop-Location
}
