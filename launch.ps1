# Gets everything Clip Cutter needs into the tools folder, then starts it.
# Nothing is installed on the computer: deleting the folder removes it all.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$app = $PSScriptRoot
$tools = Join-Path $app 'tools'
$packages = Join-Path $tools 'packages'

# Each download is a fixed version, checked against its SHA-256 before use.
$downloads = @(
    @{ exe = 'uv.exe'; label = 'setup helper (16 MB)'
       url = 'https://github.com/astral-sh/uv/releases/download/0.14.0/uv-x86_64-pc-windows-msvc.zip'
       sha = '4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f' },
    @{ exe = 'deno.exe'; label = 'YouTube helper (44 MB)'
       url = 'https://github.com/denoland/deno/releases/download/v2.9.10/deno-x86_64-pc-windows-msvc.zip'
       sha = 'a450f28de01bcad49005eb4a1963883e871c19a0a1f642292882e5d079f3482d' },
    @{ exe = 'ffmpeg.exe'; label = 'video cutter (120 MB)'
       url = 'https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip'
       sha = 'b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd' }
)

function Get-Tool($item) {
    $target = Join-Path $tools $item.exe
    if (Test-Path -LiteralPath $target) { return }
    Write-Host "Downloading the $($item.label)..."
    $zip = Join-Path $tools ($item.exe + '.zip')
    & curl.exe -fL --retry 3 --progress-bar -o $zip $item.url
    if ($LASTEXITCODE) { throw 'A download failed. Check your internet connection and open start.bat again.' }
    if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $item.sha) {
        Remove-Item -LiteralPath $zip
        throw "The download of $($item.exe) was damaged. Open start.bat again to retry."
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($zip)
    try {
        $entry = $archive.Entries | Where-Object { $_.Name -eq $item.exe } | Select-Object -First 1
        # Unpack under another name first, so a half-finished file is never mistaken for a good one.
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, "$target.part", $true)
    } finally { $archive.Dispose() }
    Move-Item -LiteralPath "$target.part" -Destination $target
    Remove-Item -LiteralPath $zip
}

function Find-Python {
    Get-ChildItem -Path (Join-Path $tools 'python\cpython-3.13.*\python.exe') -ErrorAction SilentlyContinue |
        Select-Object -Last 1 -ExpandProperty FullName
}

try {
    if (-not [Environment]::Is64BitOperatingSystem) { throw 'Clip Cutter needs 64-bit Windows.' }
    [void](New-Item -ItemType Directory -Force -Path $tools)
    if (-not (Test-Path -LiteralPath $packages)) {
        Write-Host "First launch: getting Clip Cutter ready. This happens once.`n"
    }
    foreach ($item in $downloads) { Get-Tool $item }

    $uv = Join-Path $tools 'uv.exe'
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $tools 'python'
    $env:UV_PYTHON_INSTALL_BIN = '0'
    $env:UV_PYTHON_INSTALL_REGISTRY = '0'
    $env:UV_NO_CACHE = '1'
    $env:UV_NO_CONFIG = '1'
    if (-not (Find-Python)) {
        Write-Host 'Downloading Python...'
        & $uv python install 3.13
        if ($LASTEXITCODE -or -not (Find-Python)) { throw 'Python could not be downloaded. Open start.bat again to retry.' }
    }
    $python = Find-Python

    Write-Host 'Checking for YouTube updates...'
    & $uv pip install --quiet --upgrade --python $python --target $packages -r (Join-Path $app 'requirements.txt')
    if ($LASTEXITCODE) {
        if (-not (Test-Path -LiteralPath (Join-Path $packages 'yt_dlp'))) {
            throw 'The YouTube downloader could not be fetched. Check your internet connection and open start.bat again.'
        }
        Write-Host 'Could not update right now, so using the version from last time.'
    }

    $env:PATH = "$tools;$env:PATH"
    $env:PYTHONPATH = $packages
    & $python (Join-Path $app 'server.py') --open @args
} catch {
    Write-Host "`n$($_.Exception.Message)" -ForegroundColor Red
}
