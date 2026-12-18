<#
.SYNOPSIS
    Locate a compliant Python 3.10+ (with sqlite3) or bootstrap a strictly isolated
    private Python 3.12 runtime exclusively for ra-task-pipeline.

.DESCRIPTION
    Guarantees ZERO spillover to the host machine:
      - Extracts the official Python 3.12.10 Windows Embeddable Package (SHA-256 verified)
        solely into %LOCALAPPDATA%\ra-task-pipeline\python (or -InstallDir).
      - NEVER modifies system or user PATH.
      - NEVER writes to Windows Registry or registers py.exe / .py file associations.
      - NEVER modifies or overwrites any existing Python / Conda / UE Python installation.
      - Uses CPython's native ._pth isolation so host PYTHONPATH / PYTHONHOME / user
        site-packages cannot interfere with the pipeline runtime either.

    Stdout emits a single machine-readable line on success:
        ISOLATED;<full_path_to_python.exe>
      or
        SYSTEM;<full_path_to_python.exe>
    All human progress / error messages are written to stderr.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "",
    [string]$LocalZip = "",
    [switch]$ForceIsolated,
    [switch]$NoDownload,
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"

$PyVersion = "3.12.10"
$PyPthFile = "python312._pth"
$PyZipName = "python-$PyVersion-embed-amd64.zip"
$ExpectedSha256 = "4ACBED6DD1C744B0376E3B1CF57CE906F9DC9E95E68824584C8099A63025A3C3"
$DownloadUrls = @(
    "https://www.python.org/ftp/python/$PyVersion/$PyZipName",
    "https://mirrors.huaweicloud.com/python/$PyVersion/$PyZipName",
    "https://registry.npmmirror.com/-/binary/python/$PyVersion/$PyZipName"
)

if (-not $InstallDir) {
    $baseLocal = $env:LOCALAPPDATA
    if (-not $baseLocal) {
        $baseLocal = Join-Path $env:USERPROFILE "AppData\Local"
    }
    $InstallDir = Join-Path $baseLocal "ra-task-pipeline\python"
}
if (-not $LocalZip -and $env:RA_PYTHON_LOCAL_ZIP) {
    $LocalZip = $env:RA_PYTHON_LOCAL_ZIP
}

function Write-Info([string]$Msg) {
    if (-not $Quiet) {
        [Console]::Error.WriteLine($Msg)
    }
}

function Test-CompliantPython([string]$ExePath, [string[]]$PrefixArgs) {
    if (-not $ExePath) { return "" }
    try {
        $probeCode = "import sqlite3, ssl, http.server, sys; assert sys.version_info >= (3, 10); print(sys.executable)"
        $argsList = @()
        if ($PrefixArgs) { $argsList += $PrefixArgs }
        $argsList += @("-c", $probeCode)
        $out = & $ExePath @argsList 2>$null
        if ($LASTEXITCODE -ne 0) { return "" }
        $resolved = ($out | Select-Object -Last 1)
        if ($null -eq $resolved) { return "" }
        $resolved = $resolved.ToString().Trim()
        if ($resolved -and (Test-Path -LiteralPath $resolved -PathType Leaf)) {
            # Reject Windows Store app-execution stubs if any slipped through
            if ($resolved -match '\\WindowsApps\\python(\d+(\.\d+)?)?\.exe$') {
                return ""
            }
            return $resolved
        }
    } catch {
        return ""
    }
    return ""
}

function Resolve-CommandPath([string]$Name) {
    $cmd = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd -and $cmd.Source) { return $cmd.Source }
    return ""
}

# 1. Check if our private isolated runtime is already installed and healthy
$IsolatedExe = Join-Path $InstallDir "python.exe"
$IsolatedMarker = Join-Path $InstallDir ".ra-isolated-python.json"
if ((Test-Path -LiteralPath $IsolatedExe -PathType Leaf) -and (Test-Path -LiteralPath $IsolatedMarker -PathType Leaf)) {
    $okIso = Test-CompliantPython $IsolatedExe @()
    if ($okIso) {
        Write-Output "ISOLATED;$okIso"
        exit 0
    }
}

# 2. Check existing system Python 3.10+ (with sqlite3), unless -ForceIsolated
if (-not $ForceIsolated) {
    $pyLauncher = Resolve-CommandPath "py"
    if ($pyLauncher) {
        $okSys = Test-CompliantPython $pyLauncher @("-3")
        if ($okSys) {
            Write-Output "SYSTEM;$okSys"
            exit 0
        }
    }
    $pyCmd = Resolve-CommandPath "python"
    if ($pyCmd) {
        $okSys2 = Test-CompliantPython $pyCmd @()
        if ($okSys2) {
            Write-Output "SYSTEM;$okSys2"
            exit 0
        }
    }
}

if ($NoDownload) {
    [Console]::Error.WriteLine("[ra-task-pipeline] No compliant Python 3.10+ (with sqlite3) found and -NoDownload was set.")
    exit 2
}

# 3. Bootstrap strictly isolated private Python 3.12.10 (zero PATH / Registry writes)
Write-Info ""
Write-Info "[ra-task-pipeline] 未检测到本机合规 Python 3.10+（或缺少 sqlite3），正在准备流水线专用隔离 Python $PyVersion ..."
Write-Info "[ra-task-pipeline] 目标私有目录: $InstallDir"
Write-Info "[ra-task-pipeline] 隔离承诺: 仅解压到上述私有目录，绝不修改 PATH、注册表或本机任何其他 Python。"

try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13
} catch {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
}

$ParentDir = Split-Path -Parent $InstallDir
if ($ParentDir -and -not (Test-Path -LiteralPath $ParentDir)) {
    New-Item -ItemType Directory -Path $ParentDir -Force | Out-Null
}

$TmpZip = Join-Path ([System.IO.Path]::GetTempPath()) ("ra-py-" + $PyVersion + "-" + $PID + ".zip")
$StagingDir = Join-Path $ParentDir (".python-staging-" + $PID)
$UsedSource = ""

try {
    $skipHash = ($env:RA_PYTHON_SKIP_SHA256 -eq "1")
    if ($LocalZip) {
        if (-not (Test-Path -LiteralPath $LocalZip -PathType Leaf)) {
            throw "Specified -LocalZip file does not exist: $LocalZip"
        }
        Write-Info "[ra-task-pipeline] 使用本地离线包: $LocalZip"
        Copy-Item -LiteralPath $LocalZip -Destination $TmpZip -Force
        if (-not $skipHash) {
            $got = (Get-FileHash -LiteralPath $TmpZip -Algorithm SHA256).Hash.ToUpperInvariant()
            if ($got -ne $ExpectedSha256) {
                throw "SHA-256 mismatch for local zip (expected $ExpectedSha256, got $got)"
            }
        }
        $UsedSource = "local:$LocalZip"
    } else {
        $prevProg = $ProgressPreference
        $ProgressPreference = "SilentlyContinue"
        $downloaded = $false
        $lastErr = ""
        try {
            foreach ($url in $DownloadUrls) {
                try {
                    Write-Info "[ra-task-pipeline] 正在下载 $url (约 11 MB)..."
                    if (Test-Path -LiteralPath $TmpZip) { Remove-Item -LiteralPath $TmpZip -Force }
                    Invoke-WebRequest -Uri $url -OutFile $TmpZip -UseBasicParsing -TimeoutSec 90 -Headers @{ "User-Agent" = "ra-task-pipeline-bootstrap/1.0" }
                    $got = (Get-FileHash -LiteralPath $TmpZip -Algorithm SHA256).Hash.ToUpperInvariant()
                    if ($got -ne $ExpectedSha256) {
                        Write-Info "[ra-task-pipeline] SHA-256 校验未通过 ($got)，切换下一个源..."
                        Remove-Item -LiteralPath $TmpZip -Force -ErrorAction SilentlyContinue
                        $lastErr = "SHA-256 mismatch from $url"
                        continue
                    }
                    $UsedSource = $url
                    $downloaded = $true
                    break
                } catch {
                    $lastErr = $_.Exception.Message
                    Write-Info "[ra-task-pipeline] 下载失败 ($lastErr)，尝试下一个镜像源..."
                }
            }
        } finally {
            $ProgressPreference = $prevProg
        }
        if (-not $downloaded) {
            throw "Failed to download verified $PyZipName from all sources ($lastErr). You can manually download $PyZipName and set RA_PYTHON_LOCAL_ZIP=<path> before running install_gui.bat."
        }
    }

    if (Test-Path -LiteralPath $StagingDir) {
        Remove-Item -LiteralPath $StagingDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $StagingDir -Force | Out-Null

    Write-Info "[ra-task-pipeline] 校验通过 (SHA-256 OK)，正在解压并配置双向隔离环境..."
    Expand-Archive -LiteralPath $TmpZip -DestinationPath $StagingDir -Force

    # Configure ._pth so CPython ignores host PYTHONPATH/PYTHONHOME/Registry/user-site,
    # while sitecustomize.py adds only the executed script's own directory to sys.path[0].
    $pthPath = Join-Path $StagingDir $PyPthFile
    if (-not (Test-Path -LiteralPath $pthPath -PathType Leaf)) {
        $foundPth = Get-ChildItem -LiteralPath $StagingDir -Filter "python*._pth" | Select-Object -First 1
        if ($foundPth) { $pthPath = $foundPth.FullName }
    }
    if (Test-Path -LiteralPath $pthPath -PathType Leaf) {
        $zipEntry = (Get-ChildItem -LiteralPath $StagingDir -Filter "python*.zip" | Select-Object -First 1)
        $zipLine = if ($zipEntry) { $zipEntry.Name } else { "python312.zip" }
        $pthBody = "$zipLine`r`n.`r`n`r`nimport site`r`n"
        [System.IO.File]::WriteAllText($pthPath, $pthBody, [System.Text.UTF8Encoding]::new($false))
    }

    $siteCust = @"
import os
import site
import sys

# Strictly block user site-packages so host Python environments cannot bleed in.
site.ENABLE_USER_SITE = False

# Restore standard script-directory import resolution when invoked as `python.exe path/to/script.py`.
if sys.argv and sys.argv[0] and sys.argv[0] not in ("-c", "-m", "-"):
    try:
        if os.path.isfile(sys.argv[0]):
            _script_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
            if _script_dir and _script_dir not in sys.path:
                sys.path.insert(0, _script_dir)
    except OSError:
        pass
"@
    [System.IO.File]::WriteAllText((Join-Path $StagingDir "sitecustomize.py"), $siteCust, [System.Text.UTF8Encoding]::new($false))

    $metaObj = [ordered]@{
        managed_by       = "ra-task-pipeline"
        version          = $PyVersion
        sha256           = $ExpectedSha256.ToLowerInvariant()
        isolated         = $true
        touches_path     = $false
        touches_registry = $false
        source           = $UsedSource
        installed_at     = (Get-Date).ToString("o")
    }
    $metaJson = ($metaObj | ConvertTo-Json -Depth 4) + "`n"
    [System.IO.File]::WriteAllText((Join-Path $StagingDir ".ra-isolated-python.json"), $metaJson, [System.Text.UTF8Encoding]::new($false))

    # Verify extracted runtime BEFORE swapping into place
    $stagePy = Join-Path $StagingDir "python.exe"
    $verifiedStage = Test-CompliantPython $stagePy @()
    if (-not $verifiedStage) {
        throw "Extracted isolated Python failed self-test (version >= 3.10 + sqlite3 + ssl + http.server)."
    }

    if (Test-Path -LiteralPath $InstallDir) {
        Remove-Item -LiteralPath $InstallDir -Recurse -Force
    }
    Move-Item -LiteralPath $StagingDir -Destination $InstallDir -Force

    $finalPy = Join-Path $InstallDir "python.exe"
    Write-Info "[ra-task-pipeline] 私有隔离 Python $PyVersion 就绪: $finalPy"
    Write-Output "ISOLATED;$finalPy"
    exit 0
} catch {
    [Console]::Error.WriteLine("[ERROR] $($_.Exception.Message)")
    if (Test-Path -LiteralPath $StagingDir) {
        Remove-Item -LiteralPath $StagingDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    exit 1
} finally {
    if (Test-Path -LiteralPath $TmpZip) {
        Remove-Item -LiteralPath $TmpZip -Force -ErrorAction SilentlyContinue
    }
}
