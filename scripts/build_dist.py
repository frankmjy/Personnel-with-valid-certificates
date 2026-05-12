import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Optional, Tuple


PROJECT_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = PROJECT_ROOT / "app"
BUILD_DIR = PROJECT_ROOT / "build_output"
DIST_DIR = BUILD_DIR / "CertificateQuerySystem_onefile"
PYI_WORK_DIR = BUILD_DIR / "pyinstaller_work"
SPEC_PATH = BUILD_DIR / "onefile_build.spec"
RUNTIME_BUNDLE_DIR = BUILD_DIR / "runtime_bundle"
EXE_NAME = "CertificateQueryService"

CFT_META_URL = (
    "https://googlechromelabs.github.io/"
    "chrome-for-testing/last-known-good-versions-with-downloads.json"
)
CFT_PLATFORM = "win64"
CACHE_ROOT = BUILD_DIR / ".cache" / "cft"

REQUIRED_MODULES = [
    "PyInstaller",
    "fastapi",
    "uvicorn",
    "selenium",
    "pandas",
    "openpyxl",
    "ddddocr",
]


def log(msg: str) -> None:
    print(f"[Build] {msg}")


def run_cmd(
    args: List[str], cwd: Optional[Path] = None
) -> subprocess.CompletedProcess:
    log("Running: " + " ".join(str(a) for a in args))
    env = dict(**os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    result = subprocess.run(
        [str(a) for a in args],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    if result.returncode != 0:
        if result.stdout.strip():
            log("STDOUT:\n" + result.stdout)
        if result.stderr.strip():
            log("STDERR:\n" + result.stderr)
        raise RuntimeError(f"Command failed: {' '.join(str(a) for a in args)}")
    return result


def iter_candidate_pythons() -> Iterable[Path]:
    seen = set()

    def emit(path: Path):
        key = str(path.resolve()) if path.exists() else str(path)
        if key in seen:
            return None
        seen.add(key)
        return path

    current = Path(sys.executable)
    emitted = emit(current)
    if emitted:
        yield emitted

    roots = [PROJECT_ROOT]
    if PROJECT_ROOT.parent != PROJECT_ROOT:
        roots.append(PROJECT_ROOT.parent)
    if PROJECT_ROOT.parent.parent != PROJECT_ROOT.parent:
        roots.append(PROJECT_ROOT.parent.parent)

    for root in roots:
        for venv_name in (".venv", "venv"):
            candidate = root / venv_name / "Scripts" / "python.exe"
            if candidate.exists():
                emitted = emit(candidate)
                if emitted:
                    yield emitted


def check_python_modules(python_exe: Path) -> Tuple[bool, List[str]]:
    script = (
        "import importlib.util\n"
        f"mods={REQUIRED_MODULES!r}\n"
        "missing=[m for m in mods if importlib.util.find_spec(m) is None]\n"
        "print('|'.join(missing))\n"
    )
    result = subprocess.run(
        [str(python_exe), "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )
    if result.returncode != 0:
        return False, REQUIRED_MODULES[:]
    missing = [m for m in result.stdout.strip().split("|") if m]
    return len(missing) == 0, missing


def resolve_build_python() -> Path:
    diagnostics: List[str] = []
    for python_exe in iter_candidate_pythons():
        ok, missing = check_python_modules(python_exe)
        if ok:
            log(f"Using build interpreter: {python_exe}")
            return python_exe
        diagnostics.append(f"{python_exe} missing: {', '.join(missing)}")

    detail = "\n".join(diagnostics) if diagnostics else "No Python candidate found."
    raise RuntimeError(
        "No suitable Python environment found for packaging.\n"
        "Need modules: "
        + ", ".join(REQUIRED_MODULES)
        + "\n"
        + detail
    )


def ensure_pyinstaller(build_python: Path) -> None:
    run_cmd([str(build_python), "-m", "PyInstaller", "--version"])


def ensure_clean_dirs() -> None:
    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR, ignore_errors=True)
    if PYI_WORK_DIR.exists():
        shutil.rmtree(PYI_WORK_DIR, ignore_errors=True)
    if RUNTIME_BUNDLE_DIR.exists():
        shutil.rmtree(RUNTIME_BUNDLE_DIR, ignore_errors=True)
    if SPEC_PATH.exists():
        SPEC_PATH.unlink()
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    PYI_WORK_DIR.mkdir(parents=True, exist_ok=True)


def create_spec_file() -> Path:
    server_script = APP_DIR / "server.py"
    if not server_script.exists():
        raise FileNotFoundError(f"Missing entry script: {server_script}")

    static_dir = APP_DIR / "static"
    if not static_dir.exists():
        raise FileNotFoundError(f"Missing static assets: {static_dir}")

    icon_path = static_dir / "favicon.ico"
    spec_path = SPEC_PATH

    hidden_imports = [
        "uvicorn",
        "uvicorn.logging",
        "uvicorn.protocols",
        "uvicorn.protocols.http",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan",
        "uvicorn.lifespan.on",
        "python_multipart",
        "lark_oapi",
        "selenium",
        "pandas",
        "openpyxl",
        "PIL",
        "ddddocr",
    ]

    datas = [(static_dir, "app/static")]
    if RUNTIME_BUNDLE_DIR.exists():
        datas.append((RUNTIME_BUNDLE_DIR, "runtime"))

    spec_text = f"""# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

block_cipher = None
datas = {[(str(src), dst) for src, dst in datas]!r}
binaries = []
hiddenimports = {hidden_imports!r}

tmp_ret = collect_all('ddddocr')
datas += tmp_ret[0]
binaries += tmp_ret[1]
hiddenimports += tmp_ret[2]

a = Analysis(
    [r'{server_script}'],
    pathex=[r'{APP_DIR}', r'{PROJECT_ROOT}'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='{EXE_NAME}',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    icon={repr(str(icon_path)) if icon_path.exists() else 'None'},
)
"""
    spec_path.write_text(spec_text, encoding="utf-8")
    return spec_path


def build_onefile_exe(build_python: Path) -> Path:
    spec_path = create_spec_file()

    args = [
        str(build_python),
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        f"--distpath={DIST_DIR}",
        f"--workpath={PYI_WORK_DIR}",
        str(spec_path),
    ]
    run_cmd(args, cwd=PROJECT_ROOT)

    exe_path = DIST_DIR / f"{EXE_NAME}.exe"
    if not exe_path.exists():
        raise FileNotFoundError(f"Expected exe not found: {exe_path}")
    return exe_path


def fetch_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _pick_platform_url(download_items: List[dict], platform: str) -> str:
    for item in download_items:
        if item.get("platform") == platform and item.get("url"):
            return item["url"]
    return ""


def resolve_cft_urls() -> Tuple[str, str, str]:
    meta = fetch_json(CFT_META_URL)
    stable = (meta.get("channels") or {}).get("Stable") or {}
    version = stable.get("version")
    downloads = stable.get("downloads") or {}

    chrome_url = _pick_platform_url(downloads.get("chrome") or [], CFT_PLATFORM)
    driver_url = _pick_platform_url(downloads.get("chromedriver") or [], CFT_PLATFORM)

    if not version or not chrome_url or not driver_url:
        raise RuntimeError("Failed to resolve Chrome for Testing stable download URLs")

    return version, chrome_url, driver_url


def download_with_cache(url: str, cache_file: Path) -> Path:
    cache_file.parent.mkdir(parents=True, exist_ok=True)

    if cache_file.exists() and cache_file.stat().st_size > 0:
        log(f"Using cached file: {cache_file.name}")
        return cache_file

    tmp_file = cache_file.with_suffix(cache_file.suffix + ".part")
    if tmp_file.exists():
        tmp_file.unlink()

    log(f"Downloading: {url}")
    try:
        with urllib.request.urlopen(url, timeout=180) as resp, open(tmp_file, "wb") as out:
            shutil.copyfileobj(resp, out)
        tmp_file.replace(cache_file)
        return cache_file
    except Exception as exc:
        if tmp_file.exists():
            tmp_file.unlink()
        if cache_file.exists() and cache_file.stat().st_size > 0:
            log(f"Download failed, fallback to cache: {cache_file.name} ({exc})")
            return cache_file
        raise RuntimeError(f"Download failed and no cache available: {url} ({exc})")


def extract_zip(zip_file: Path, dst: Path) -> Path:
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    dst.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_file, "r") as zf:
        zf.extractall(dst)
    return dst


def find_single_file(root: Path, filename: str) -> Path:
    matches = list(root.rglob(filename))
    if not matches:
        raise FileNotFoundError(f"Missing file in archive: {filename}")
    return matches[0]


def prepare_bundled_browser(runtime_dir: Path = RUNTIME_BUNDLE_DIR) -> None:
    version, chrome_url, driver_url = resolve_cft_urls()
    log(f"Resolved Chrome for Testing Stable version: {version}")

    version_cache = CACHE_ROOT / version
    chrome_zip = download_with_cache(chrome_url, version_cache / "chrome-win64.zip")
    driver_zip = download_with_cache(
        driver_url, version_cache / "chromedriver-win64.zip"
    )

    if runtime_dir.exists():
        shutil.rmtree(runtime_dir, ignore_errors=True)
    runtime_dir.mkdir(parents=True, exist_ok=True)

    try:
        temp_ctx = tempfile.TemporaryDirectory(
            prefix="cft_unpack_", dir=str(BUILD_DIR), ignore_cleanup_errors=True
        )
    except TypeError:
        temp_ctx = tempfile.TemporaryDirectory(prefix="cft_unpack_", dir=str(BUILD_DIR))

    with temp_ctx as td:
        temp_dir = Path(td)
        chrome_unpacked = extract_zip(chrome_zip, temp_dir / "chrome")
        driver_unpacked = extract_zip(driver_zip, temp_dir / "driver")

        chrome_exe = find_single_file(chrome_unpacked, "chrome.exe")
        chrome_root = chrome_exe.parent

        driver_exe = find_single_file(driver_unpacked, "chromedriver.exe")

        target_chrome_dir = runtime_dir / "chrome"
        shutil.copytree(chrome_root, target_chrome_dir)
        shutil.copy2(driver_exe, runtime_dir / "chromedriver.exe")

    metadata = {
        "channel": "Stable",
        "platform": CFT_PLATFORM,
        "version": version,
        "chrome_url": chrome_url,
        "chromedriver_url": driver_url,
        "build_time_utc": datetime.now(timezone.utc).isoformat(),
    }
    (runtime_dir / "browser_version.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    log(f"Bundled browser prepared: {runtime_dir}")


def copy_runtime_to_dist() -> None:
    dst = DIST_DIR / "runtime"
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(RUNTIME_BUNDLE_DIR, dst)
    log(f"Copied external runtime folder: {dst}")


def write_default_config(path: Path, filename: str) -> None:
    # Keep defaults minimal; server.py fills missing fields on first start.
    payload = {}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def copy_external_configs() -> None:
    config_names = ["users.json", "security_config.json", "user_configs.json"]
    for name in config_names:
        src = APP_DIR / name
        dst = DIST_DIR / name
        if src.exists():
            shutil.copy2(src, dst)
            log(f"Copied config: {name}")
        else:
            write_default_config(dst, name)
            log(f"Created default config: {name}")


def write_readme(exe_path: Path) -> None:
    readme = DIST_DIR / "README.txt"
    readme.write_text(
        "\n".join(
            [
                "CertificateQueryService (onefile + bundled browser)",
                "",
                f"1) Start: {exe_path.name}",
                "",
                "2) External configs (same directory as EXE):",
                "   - users.json",
                "   - security_config.json",
                "   - user_configs.json",
                "",
                "3) Browser runtime (bundled):",
                "   - Chrome/Chromedriver are embedded into the EXE for onefile startup.",
                "   - A runtime/ folder is also copied next to the EXE for faster startup and troubleshooting.",
                "   - If you send only the EXE, it can still find the embedded runtime after PyInstaller extraction.",
                "",
                "4) Troubleshooting:",
                "   - If antivirus deletes runtime files, rerun build_dist.py.",
                "   - Ensure output directory is writable.",
                "   - Rebuild package to restore missing runtime files.",
            ]
        ),
        encoding="utf-8",
    )
    # Robust launcher implementation: keep .bat files minimal and put the
    # real logic in PowerShell to avoid cmd.exe parsing issues with UTF-8 and
    # nested parentheses.
    (DIST_DIR / "start.bat").write_text(
        '@echo off\npowershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1"\npause\n',
        encoding="ascii",
    )
    (DIST_DIR / "stop.bat").write_text(
        '@echo off\npowershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1"\npause\n',
        encoding="ascii",
    )
    (DIST_DIR / "启动系统.bat").write_text(
        '@echo off\ncall "%~dp0start.bat"\n',
        encoding="ascii",
    )
    (DIST_DIR / "停止系统.bat").write_text(
        '@echo off\ncall "%~dp0stop.bat"\n',
        encoding="ascii",
    )
    (DIST_DIR / "start.ps1").write_text(
        r"""$ErrorActionPreference = "Stop"

$Root = $PSScriptRoot
Set-Location $Root

$Exe = Join-Path $Root "CertificateQueryService.exe"
$LogDir = Join-Path $Root "logs"
$OutDir = Join-Path $Root "outputs"
$PidFile = Join-Path $OutDir "service.pid"
$PortFile = Join-Path $OutDir "service.port"

if (-not (Test-Path $Exe)) {
    Write-Host "[ERROR] Missing CertificateQueryService.exe. Please keep the package files together."
    exit 1
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

if (Test-Path $PidFile) {
    $OldPid = (Get-Content $PidFile -Raw).Trim()
    if ($OldPid) {
        try {
            Get-Process -Id ([int]$OldPid) -ErrorAction Stop | Out-Null
            $RunningPort = "58000"
            if (Test-Path $PortFile) {
                $RunningPort = (Get-Content $PortFile -Raw).Trim()
            }
            Write-Host "[INFO] Service is already running: http://127.0.0.1:$RunningPort"
            Start-Process "http://127.0.0.1:$RunningPort"
            exit 0
        } catch {
            Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
            Remove-Item $PortFile -Force -ErrorAction SilentlyContinue
        }
    }
}

if (Test-Path $PortFile) {
    $RunningPort = (Get-Content $PortFile -Raw).Trim()
    try {
        $Response = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$RunningPort/api/me" -TimeoutSec 2
        if ($Response.StatusCode -ge 200) {
            $Listener = Get-NetTCPConnection -LocalPort ([int]$RunningPort) -State Listen -ErrorAction SilentlyContinue |
                Select-Object -First 1
            if ($Listener) {
                Set-Content -Path $PidFile -Value $Listener.OwningProcess -Encoding ASCII
            }
            Write-Host "[INFO] Service is already running: http://127.0.0.1:$RunningPort"
            Start-Process "http://127.0.0.1:$RunningPort"
            exit 0
        }
    } catch {
        Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
        Remove-Item $PortFile -Force -ErrorAction SilentlyContinue
    }
}

$Port = $null
foreach ($Candidate in 58000..58010) {
    $Used = Get-NetTCPConnection -LocalPort $Candidate -State Listen -ErrorAction SilentlyContinue
    if (-not $Used) {
        $Port = $Candidate
        break
    }
}

if (-not $Port) {
    Write-Host "[ERROR] Ports 58000-58010 are all in use. Please close another service and retry."
    exit 1
}

Write-Host "[START] Starting Certificate Query System on port $Port ..."
try {
    $StartInfo = New-Object System.Diagnostics.ProcessStartInfo
    $StartInfo.FileName = $Exe
    $StartInfo.WorkingDirectory = $Root
    $StartInfo.UseShellExecute = $false
    $StartInfo.CreateNoWindow = $true
    $StartInfo.EnvironmentVariables["PORT"] = [string]$Port
    $StartInfo.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"
    $StartInfo.EnvironmentVariables["PYTHONUTF8"] = "1"
    $Process = [System.Diagnostics.Process]::Start($StartInfo)
} catch {
    Write-Host "[ERROR] Failed to start service executable."
    Write-Host $_.Exception.Message
    Write-Host "[INFO] Run debug_start.bat to see the raw startup error."
    exit 1
}

Set-Content -Path $PidFile -Value $Process.Id -Encoding ASCII
Set-Content -Path $PortFile -Value $Port -Encoding ASCII

Write-Host "[WAIT] Waiting for service startup. First run can take 30-90 seconds."
$Ready = $false
foreach ($i in 1..120) {
    try {
        $Response = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$Port/api/me" -TimeoutSec 2
        if ($Response.StatusCode -ge 200) {
            $Ready = $true
            break
        }
    } catch {
        if ($Process.HasExited) {
            break
        }
        Start-Sleep -Seconds 1
    }
}

if ($Ready) {
    $Listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($Listener) {
        Set-Content -Path $PidFile -Value $Listener.OwningProcess -Encoding ASCII
    }
    Write-Host "[OK] Service is ready: http://127.0.0.1:$Port"
    Start-Process "http://127.0.0.1:$Port"
    exit 0
}

if ($Process.HasExited) {
    Write-Host "[ERROR] Service exited before becoming ready. ExitCode: $($Process.ExitCode)"
    Write-Host "[INFO] Run debug_start.bat to see the raw startup error."
    exit 1
}

Write-Host "[WARN] Service is still starting. Opening browser anyway."
Write-Host "[INFO] If the page does not open after a refresh, run debug_start.bat."
Start-Process "http://127.0.0.1:$Port"
exit 0
""",
        encoding="utf-8",
    )
    (DIST_DIR / "stop.ps1").write_text(
        r"""$ErrorActionPreference = "SilentlyContinue"

$Root = $PSScriptRoot
Set-Location $Root

$OutDir = Join-Path $Root "outputs"
$PidFile = Join-Path $OutDir "service.pid"
$PortFile = Join-Path $OutDir "service.port"
$Stopped = $false

if (Test-Path $PidFile) {
    $PidText = (Get-Content $PidFile -Raw).Trim()
    if ($PidText) {
        Stop-Process -Id ([int]$PidText) -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 1
        try {
            Get-Process -Id ([int]$PidText) -ErrorAction Stop | Out-Null
        } catch {
            Write-Host "[OK] Stopped service process: $PidText"
            $Stopped = $true
        }
    }
}

$Items = Get-CimInstance Win32_Process |
    Where-Object {
        $_.Name -eq "CertificateQueryService.exe" -and
        $_.ExecutablePath -like ($Root + "*")
    }
foreach ($Item in $Items) {
    Stop-Process -Id $Item.ProcessId -Force -ErrorAction SilentlyContinue
    $Stopped = $true
}
if ($Items) {
    Write-Host "[OK] Stopped Certificate Query System in this folder."
}

Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
Remove-Item $PortFile -Force -ErrorAction SilentlyContinue

if (-not $Stopped) {
    Write-Host "[INFO] No running service was found for this folder."
}
""",
        encoding="utf-8",
    )
    (DIST_DIR / "debug_start.bat").write_text(
        r"""@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PORT=58000
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
echo [DEBUG] Starting CertificateQueryService.exe in foreground on port %PORT%
echo [DEBUG] Close this window to stop the service.
echo --------------------------------------------------
CertificateQueryService.exe
echo --------------------------------------------------
echo [DEBUG] Service exited with code %ERRORLEVEL%.
pause
""",
        encoding="ascii",
    )
    (DIST_DIR / "诊断启动.bat").write_text(
        '@echo off\ncall "%~dp0debug_start.bat"\n',
        encoding="ascii",
    )


def write_deploy_helpers() -> None:
    (DIST_DIR / "启动系统.bat").write_text(
        r"""@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
cd /d "%~dp0"
title 证书查询系统 - 启动器

set "EXE=CertificateQueryService.exe"
set "PORT_START=58000"
set "PORT_END=58010"
set "LOG_DIR=logs"
set "OUT_DIR=outputs"

if not exist "%EXE%" (
    echo [ERROR] 未找到 %EXE%，请确认安装包完整。
    pause
    exit /b 1
)

if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"
if not exist "%OUT_DIR%" mkdir "%OUT_DIR%"

if exist "%OUT_DIR%\service.pid" (
    set /p OLD_PID=<"%OUT_DIR%\service.pid"
    powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Get-Process -Id %OLD_PID% -ErrorAction Stop | Out-Null; exit 0 } catch { exit 1 }" >nul 2>&1
    if !errorlevel! equ 0 (
        if exist "%OUT_DIR%\service.port" (
            set /p PORT=<"%OUT_DIR%\service.port"
        ) else (
            set "PORT=%PORT_START%"
        )
        echo [INFO] 服务已在运行，正在打开浏览器: http://127.0.0.1:!PORT!
        start "" "http://127.0.0.1:!PORT!"
        goto MONITOR
    )
)

for /f %%p in ('powershell -NoProfile -ExecutionPolicy Bypass -Command "$start=%PORT_START%; $end=%PORT_END%; for($p=$start; $p -le $end; $p++){ $used=Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue; if(-not $used){ Write-Output $p; break } }"') do (
    set "PORT=%%p"
)

if not defined PORT (
    echo [ERROR] 端口 %PORT_START%-%PORT_END% 均被占用，请关闭占用程序后重试。
    pause
    exit /b 1
)

echo [START] 正在启动证书查询系统，端口: %PORT%
set "DEPLOY_PORT=%PORT%"
for /f %%p in ('powershell -NoProfile -ExecutionPolicy Bypass -Command "$root=(Get-Location).Path; $env:PORT=$env:DEPLOY_PORT; $p=Start-Process -FilePath (Join-Path $root '%EXE%') -WorkingDirectory $root -RedirectStandardOutput (Join-Path $root '%LOG_DIR%\service.log') -RedirectStandardError (Join-Path $root '%LOG_DIR%\service.err.log') -WindowStyle Hidden -PassThru; Write-Output $p.Id"') do (
    set "PID=%%p"
)

if not defined PID (
    echo [ERROR] 启动失败，请查看 %LOG_DIR%\service.err.log
    pause
    exit /b 1
)

> "%OUT_DIR%\service.pid" echo %PID%
> "%OUT_DIR%\service.port" echo %PORT%

echo [WAIT] 正在等待服务就绪，首次启动可能需要 30-90 秒...
for /l %%i in (1,1,90) do (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $r=Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:%PORT%/api/me' -TimeoutSec 2; if($r.StatusCode -ge 200){ exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
    if !errorlevel! equ 0 (
        echo.
        echo [OK] 服务已启动: http://127.0.0.1:%PORT%
        start "" "http://127.0.0.1:%PORT%"
        goto MONITOR
    )
    <nul set /p "=."
    timeout /t 1 /nobreak >nul
)

echo.
echo [WARN] 服务启动较慢，已尝试打开浏览器；如页面暂不可用，请稍后刷新。
echo [INFO] 如持续失败，请查看 %LOG_DIR%\service.err.log
start "" "http://127.0.0.1:%PORT%"

:MONITOR
echo --------------------------------------------------
echo 系统运行中。关闭本窗口不会停止服务。
echo 停止服务请运行: 停止系统.bat
echo 日志文件: %LOG_DIR%\service.log
echo --------------------------------------------------
pause
""",
        encoding="utf-8",
    )
    (DIST_DIR / "停止系统.bat").write_text(
        r"""@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
cd /d "%~dp0"
title 证书查询系统 - 停止器

set "OUT_DIR=outputs"
set "STOPPED=0"

if exist "%OUT_DIR%\service.pid" (
    set /p PID=<"%OUT_DIR%\service.pid"
    powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Stop-Process -Id %PID% -Force -ErrorAction Stop; exit 0 } catch { exit 1 }" >nul 2>&1
    if !errorlevel! equ 0 (
        echo [OK] 已停止服务进程: %PID%
        set "STOPPED=1"
    )
)

if "%STOPPED%"=="0" (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$root=(Get-Location).Path; $items=Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'CertificateQueryService.exe' -and $_.ExecutablePath -like ($root + '*') }; foreach($item in $items){ Stop-Process -Id $item.ProcessId -Force }; if($items){ exit 0 } else { exit 1 }" >nul 2>&1
    if !errorlevel! equ 0 (
        echo [OK] 已停止当前目录下的证书查询服务。
        set "STOPPED=1"
    )
)

if exist "%OUT_DIR%\service.pid" del /f /q "%OUT_DIR%\service.pid" >nul 2>&1
if exist "%OUT_DIR%\service.port" del /f /q "%OUT_DIR%\service.port" >nul 2>&1

if "%STOPPED%"=="0" (
    echo [INFO] 未发现正在运行的本系统服务。
)

pause
""",
        encoding="utf-8",
    )
    (DIST_DIR / "部署说明.txt").write_text(
        "\n".join(
            [
                "证书查询系统 Pro - Windows 部署说明",
                "",
                "一、部署方式",
                "1. 将整个文件夹复制到目标机器，例如 D:\\CertificateQuerySystem。",
                "2. 双击“启动系统.bat”。",
                "3. 脚本会自动选择 58000-58010 中的空闲端口，启动服务，并打开浏览器。",
                "4. 如需停止服务，双击“停止系统.bat”。",
                "",
                "二、包内已包含",
                "- CertificateQueryService.exe：后端服务与前端页面",
                "- runtime\\chrome：内置 Chrome for Testing",
                "- runtime\\chromedriver.exe：内置浏览器驱动",
                "- users.json：用户配置",
                "- user_configs.json：飞书多维表配置",
                "- security_config.json：安全配置",
                "",
                "三、定时任务",
                "- 每天 02:00 检查飞书多维表是否有新增/更新人员。",
                "- 每周四 03:00 执行全量查询并回填飞书多维表。",
                "- 综合管理、安全&消防工程师、FOC 岗位会自动跳过，不计入无证件信息。",
                "",
                "四、常见问题",
                "- 如果启动失败，先看 logs\\service.err.log。",
                "- 目标机器需要能访问飞书开放平台和证件查询网站。",
                "- 如果安全软件拦截 exe 或 runtime 目录，请将本文件夹加入信任列表。",
                "- 如果要更换飞书多维表配置，修改 user_configs.json 后重启服务。",
            ]
        ),
        encoding="utf-8",
    )


def main() -> None:
    log("Building onefile distribution with bundled browser runtime...")
    build_python = resolve_build_python()
    ensure_pyinstaller(build_python)
    ensure_clean_dirs()
    prepare_bundled_browser(RUNTIME_BUNDLE_DIR)
    exe_path = build_onefile_exe(build_python)
    copy_external_configs()
    copy_runtime_to_dist()
    write_readme(exe_path)
    write_deploy_helpers()
    log("Build complete.")
    log(f"Output: {DIST_DIR}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"FATAL: {e}")
        sys.exit(1)
