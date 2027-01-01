<#
.SYNOPSIS
    One-click Windows portable bundle builder for MyStock.
.DESCRIPTION
    Automatically downloads and caches the Windows embeddable Python runtime,
    installs the slim dependency set (without matplotlib/akshare), runs
    windows/slim_bundle.py, copies project code & launcher, runs an import
    smoke test, and compresses the output archive (.7z via 7-Zip or .zip).
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File windows\build_bundle.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File windows\build_bundle.ps1 -RebuildPython
#>
[CmdletBinding()]
param(
    [string]$PythonVersion = "3.12.8",
    [string]$OutDir = "",
    [string]$CacheDir = "",
    [string]$PipIndex = "https://pypi.tuna.tsinghua.edu.cn/simple",
    [string]$Tdx2dbPath = "",
    [switch]$RebuildPython,
    [switch]$SkipPython,
    [switch]$KeepPip,
    [switch]$NoArchive
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Ensure TLS 1.2 for Windows PowerShell 5.1 downloads
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ([string]::IsNullOrWhiteSpace($OutDir)) {
    $OutDir = Join-Path $RepoRoot "dist\MyStock"
}
if ([string]::IsNullOrWhiteSpace($CacheDir)) {
    $CacheDir = Join-Path $RepoRoot "dist\.cache"
}

$PyDir = Join-Path $OutDir "python"
$PyExe = Join-Path $PyDir "python.exe"
$SlimScript = Join-Path $RepoRoot "windows\slim_bundle.py"

function Assert-LastExit {
    param([string]$Step)
    if ($LASTEXITCODE -ne 0) {
        throw "Step failed ($Step) with exit code $LASTEXITCODE"
    }
}

function Get-DirBytes {
    param([string]$Path)
    if (-not (Test-Path $Path)) { return [int64]0 }
    $sum = [int64]0
    foreach ($f in @(Get-ChildItem -Path $Path -Recurse -File -ErrorAction SilentlyContinue)) {
        $sum += [int64]$f.Length
    }
    return $sum
}

function Test-EmbeddedPythonReady {
    param([string]$PythonExe)
    if (-not (Test-Path $PythonExe)) { return $false }
    $sitePkgs = Join-Path (Split-Path -Parent $PythonExe) "Lib\site-packages"
    foreach ($legacy in @("streamlit", "plotly", "pyarrow", "matplotlib")) {
        if (Test-Path (Join-Path $sitePkgs $legacy)) {
            Write-Host "[AUTO]  Detected legacy package '$legacy' in $sitePkgs -> rebuilding slim Python"
            return $false
        }
    }
    $prevPref = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        & $PythonExe -c "import duckdb, pandas, yaml, click, nicegui" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

function Download-IfMissing {
    param([string]$Url, [string]$Dest)
    if (Test-Path $Dest) {
        Write-Host "[CACHE] Reusing $Dest"
        return
    }
    $parent = Split-Path -Parent $Dest
    if (-not (Test-Path $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
    Write-Host "[DOWN]  $Url -> $Dest"
    $tmp = "$Dest.tmp"
    Invoke-WebRequest -Uri $Url -OutFile $tmp -UseBasicParsing
    Move-Item -Path $tmp -Destination $Dest -Force
}

function Copy-CleanTree {
    param([string]$Src, [string]$Dst)
    if (-not (Test-Path $Src)) { return }
    if (Test-Path $Dst) { Remove-Item -Path $Dst -Recurse -Force }
    New-Item -ItemType Directory -Path $Dst -Force | Out-Null
    Get-ChildItem -Path $Src -Force | ForEach-Object {
        if ($_.Name -eq "__pycache__" -or $_.Name -eq ".pytest_cache") { return }
        $target = Join-Path $Dst $_.Name
        if ($_.PSIsContainer) {
            Copy-CleanTree -Src $_.FullName -Dst $target
        } else {
            if ($_.Extension -in @(".pyc", ".pyo")) { return }
            Copy-Item -Path $_.FullName -Destination $target -Force
        }
    }
}

Write-Host "============================================================"
Write-Host " MyStock Windows Portable Bundle Builder"
Write-Host " Repo   : $RepoRoot"
Write-Host " Output : $OutDir"
Write-Host "============================================================"

if (-not (Test-Path $OutDir)) {
    New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
}

# ------------------------------------------------------------------
# Step 1: Prepare & slim embedded Python runtime (auto-reuse if healthy)
# ------------------------------------------------------------------
$canReusePython = $false
if (-not $RebuildPython) {
    if ($SkipPython -and (Test-Path $PyExe)) {
        $canReusePython = $true
    } elseif (Test-EmbeddedPythonReady -PythonExe $PyExe) {
        $canReusePython = $true
    }
}

if ($canReusePython) {
    Write-Host "[AUTO]  Found ready embedded Python at $PyDir -> reusing (pass -RebuildPython to force rebuild)"
} else {
    $embedZipName = "python-$PythonVersion-embed-amd64.zip"
    $embedZipPath = Join-Path $CacheDir $embedZipName
    $embedUrl = "https://www.python.org/ftp/python/$PythonVersion/$embedZipName"
    $getPipPath = Join-Path $CacheDir "get-pip.py"
    $getPipUrl = "https://bootstrap.pypa.io/get-pip.py"

    Download-IfMissing -Url $embedUrl -Dest $embedZipPath
    Download-IfMissing -Url $getPipUrl -Dest $getPipPath

    if (Test-Path $PyDir) {
        Write-Host "[CLEAN] Removing old $PyDir"
        Remove-Item -Path $PyDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $PyDir -Force | Out-Null

    Write-Host "[UNZIP] Extracting $embedZipName -> $PyDir"
    Expand-Archive -Path $embedZipPath -DestinationPath $PyDir -Force

    # Enable site-packages and add parent bundle root to sys.path in pythonXX._pth
    $pthFile = Get-ChildItem -Path $PyDir -Filter "python*._pth" | Select-Object -First 1
    if ($null -eq $pthFile) {
        throw "Could not find python*._pth in $PyDir"
    }
    $pthContent = Get-Content -Path $pthFile.FullName -Raw
    $pthContent = $pthContent -replace "(?m)^#\s*import\s+site\s*$", "import site"
    if ($pthContent -notmatch "(?m)^\.\.\s*$") {
        $pthContent = "..`r`n" + $pthContent
    }
    [System.IO.File]::WriteAllText($pthFile.FullName, $pthContent, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "[PATCH] Updated $($pthFile.Name) (enabled site-packages + '..')"

    # Install pip
    Write-Host "[PIP]   Bootstrapping pip..."
    $pipArgs = @($getPipPath, "--no-warn-script-location")
    if (-not [string]::IsNullOrWhiteSpace($PipIndex)) {
        $pipArgs += @("-i", $PipIndex)
    }
    & $PyExe @pipArgs
    Assert-LastExit "install pip"

    # Install slim runtime dependencies (NiceGUI, no streamlit/pyarrow/plotly/matplotlib/akshare)
    Write-Host "[DEPS]  Installing slim dependencies..."
    $deps = @("duckdb>=0.10", "pandas>=2.0", "pyyaml>=6.0", "click>=8.0", "nicegui>=2.0")
    $installArgs = @("-m", "pip", "install", "--no-cache-dir", "--no-warn-script-location")
    if (-not [string]::IsNullOrWhiteSpace($PipIndex)) {
        $installArgs += @("-i", $PipIndex)
    }
    $installArgs += $deps
    & $PyExe @installArgs
    Assert-LastExit "pip install dependencies"

    # Slim embedded Python directory
    Write-Host "[SLIM]  Running windows\slim_bundle.py..."
    $slimArgs = @($SlimScript, "--python-dir", $PyDir)
    if (-not $KeepPip) {
        $slimArgs += "--strip-pip"
    }
    & $PyExe @slimArgs
    Assert-LastExit "slim_bundle.py"
}

# ------------------------------------------------------------------
# Step 2: Sync project code & launcher
# ------------------------------------------------------------------
Write-Host "[COPY]  Syncing project directories..."
foreach ($dirName in @("cli", "core", "ui", "sql", "config")) {
    $src = Join-Path $RepoRoot $dirName
    $dst = Join-Path $OutDir $dirName
    Copy-CleanTree -Src $src -Dst $dst
}

# Launcher & packaging README (fail loudly if missing)
$launcherSrc = Join-Path $RepoRoot "windows\启动.bat"
if (-not (Test-Path $launcherSrc)) {
    throw "Launcher script not found: $launcherSrc"
}
Copy-Item -Path $launcherSrc -Destination (Join-Path $OutDir "启动.bat") -Force
Write-Host "[COPY]  Included 启动.bat"

$readmeSrc = Join-Path $RepoRoot "windows\README_打包说明.md"
if (Test-Path $readmeSrc) {
    Copy-Item -Path $readmeSrc -Destination (Join-Path $OutDir "README_打包说明.md") -Force
    Write-Host "[COPY]  Included README_打包说明.md"
}

# Re-run slim_bundle.py even when reusing cached Python so new prune rules apply immediately
Write-Host "[SLIM]  Ensuring embedded Python is slimmed..."
$reSlimArgs = @($SlimScript, "--python-dir", $PyDir)
if (-not $KeepPip) { $reSlimArgs += "--strip-pip" }
& $PyExe @reSlimArgs
Assert-LastExit "slim_bundle.py"

# Ensure data/ directory exists
$dataDir = Join-Path $OutDir "data"
if (-not (Test-Path $dataDir)) {
    New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
} else {
    $dbFiles = @(Get-ChildItem -Path $dataDir -Filter "*.db*" -File -ErrorAction SilentlyContinue)
    if ($dbFiles.Count -gt 0) {
        $dbBytes = [int64]0
        foreach ($df in $dbFiles) { $dbBytes += [int64]$df.Length }
        $dbMB = [math]::Round($dbBytes / 1MB, 1)
        Write-Warning "Found database files in $dataDir ($dbMB MB) — remove them before zipping if you want a clean distribution!"
    }
}

# Copy tdx2db.exe if provided or found at repo root
if ([string]::IsNullOrWhiteSpace($Tdx2dbPath)) {
    $candidate = Join-Path $RepoRoot "tdx2db.exe"
    if (Test-Path $candidate) { $Tdx2dbPath = $candidate }
}
if (-not [string]::IsNullOrWhiteSpace($Tdx2dbPath) -and (Test-Path $Tdx2dbPath)) {
    Copy-Item -Path $Tdx2dbPath -Destination (Join-Path $OutDir "tdx2db.exe") -Force
    Write-Host "[COPY]  Included tdx2db.exe from $Tdx2dbPath"
} else {
    Write-Warning "tdx2db.exe not found; copy it into $OutDir before distribution if needed."
}

# ------------------------------------------------------------------
# Step 3: Smoke test embedded Python imports
# ------------------------------------------------------------------
Write-Host "[CHECK] Verifying embedded Python imports..."
& $PyExe -c "import duckdb, pandas, yaml, click, nicegui; from ui.app import build_app; from core.sentiment_sync import _parse_zt_pool; from core.sw_sync import fetch_industry_boards; print('[CHECK] OK - pandas', pandas.__version__, 'duckdb', duckdb.__version__, 'nicegui', nicegui.__version__)"
Assert-LastExit "import smoke test"

$totalBytes = Get-DirBytes -Path $OutDir
$totalMB = [math]::Round($totalBytes / 1MB, 1)
Write-Host "[SIZE]  Uncompressed bundle size: $totalMB MB ($OutDir)"
$spDir = Join-Path $PyDir "Lib\site-packages"
if (Test-Path $spDir) {
    $topPkgs = @(Get-ChildItem -Path $spDir -Directory -ErrorAction SilentlyContinue | ForEach-Object {
        $b = Get-DirBytes -Path $_.FullName
        [PSCustomObject]@{ Name = $_.Name; MB = [math]::Round($b / 1MB, 1) }
    } | Sort-Object -Property MB -Descending | Select-Object -First 8)
    Write-Host "[SIZE]  Top packages in site-packages:"
    foreach ($p in $topPkgs) {
        Write-Host ("        - {0,-22} {1,6:N1} MB" -f $p.Name, $p.MB)
    }
}

# ------------------------------------------------------------------
# Step 4: Compress archive (.7z preferred, fallback .zip)
# ------------------------------------------------------------------
if (-not $NoArchive) {
    $stamp = Get-Date -Format "yyyyMMdd"
    $distRoot = Split-Path -Parent $OutDir
    $folderName = Split-Path -Leaf $OutDir

    $sevenZip = $null
    $cmd7z = Get-Command "7z.exe" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $cmd7z) {
        $sevenZip = $cmd7z.Source
    } elseif (Test-Path "C:\Program Files\7-Zip\7z.exe") {
        $sevenZip = "C:\Program Files\7-Zip\7z.exe"
    } elseif (Test-Path "C:\Program Files (x86)\7-Zip\7z.exe") {
        $sevenZip = "C:\Program Files (x86)\7-Zip\7z.exe"
    }

    if ($sevenZip) {
        $archivePath = Join-Path $distRoot "MyStock-win64-$stamp.7z"
        if (Test-Path $archivePath) { Remove-Item -Path $archivePath -Force }
        Write-Host "[PACK]  Compressing with 7-Zip Ultra -> $archivePath"
        Push-Location $distRoot
        try {
            & $sevenZip a -t7z -m0=lzma2 -mx=9 -mmt=on $archivePath $folderName
            Assert-LastExit "7z compress"
        } finally {
            Pop-Location
        }
    } else {
        $archivePath = Join-Path $distRoot "MyStock-win64-$stamp.zip"
        if (Test-Path $archivePath) { Remove-Item -Path $archivePath -Force }
        Write-Host "[PACK]  7-Zip not found; compressing with built-in zip -> $archivePath"
        Compress-Archive -Path $OutDir -DestinationPath $archivePath -CompressionLevel Optimal
    }

    $arcMB = [math]::Round((Get-Item $archivePath).Length / 1MB, 1)
    Write-Host "[DONE]  Archive ready: $archivePath ($arcMB MB)"
} else {
    Write-Host "[DONE]  Bundle folder ready: $OutDir"
}
