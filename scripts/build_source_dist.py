import hashlib
import shutil
import zipfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BUILD_DIR = PROJECT_ROOT / "build_output"
DIST_DIR = BUILD_DIR / "source_deploy"
ZIP_PATH = BUILD_DIR / "CertificateQuerySystem_20260501_source_noexe.zip"


APP_FILES = [
    "__init__.py",
    "server.py",
    "main.py",
    "certificate_query.py",
    "feishu_reader.py",
    "task_manager.py",
    "cleanup.py",
    "https_support.py",
    "certificate_system_full.py",
    "users.json",
    "user_configs.json",
    "security_config.json",
]


def write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding=encoding, newline="\n")


def copy_tree(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def prepare_dist() -> None:
    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR, ignore_errors=True)
    DIST_DIR.mkdir(parents=True, exist_ok=True)

    shutil.copy2(PROJECT_ROOT / "requirements.txt", DIST_DIR / "requirements.txt")
    if (PROJECT_ROOT / "https_hosts.txt").exists():
        shutil.copy2(PROJECT_ROOT / "https_hosts.txt", DIST_DIR / "https_hosts.txt")

    app_dst = DIST_DIR / "app"
    app_dst.mkdir(parents=True, exist_ok=True)
    for name in APP_FILES:
        src = PROJECT_ROOT / "app" / name
        if src.exists():
            shutil.copy2(src, app_dst / name)
    copy_tree(PROJECT_ROOT / "app" / "static", app_dst / "static")

    scripts_dst = DIST_DIR / "scripts"
    scripts_dst.mkdir(parents=True, exist_ok=True)
    for name in ("pick_port.py", "cleanup_project.py"):
        src = PROJECT_ROOT / "scripts" / name
        if src.exists():
            shutil.copy2(src, scripts_dst / name)

    write_launchers()


def write_launchers() -> None:
    write_text(
        DIST_DIR / "安装依赖.bat",
        '@echo off\npowershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1"\npause\n',
        encoding="ascii",
    )
    write_text(
        DIST_DIR / "启动系统.bat",
        '@echo off\npowershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1"\npause\n',
        encoding="ascii",
    )
    write_text(
        DIST_DIR / "停止系统.bat",
        '@echo off\npowershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1"\npause\n',
        encoding="ascii",
    )
    write_text(
        DIST_DIR / "诊断启动.bat",
        r"""@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PORT=58000
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -m app.server
) else (
  python -m app.server
)
pause
""",
        encoding="ascii",
    )
    write_text(
        DIST_DIR / "install.ps1",
        r'''$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
Set-Location $Root

function Find-Python {
    $commands = @(
        @{File="py"; Args=@("-3.12")},
        @{File="py"; Args=@("-3")},
        @{File="python"; Args=@()}
    )
    foreach ($cmd in $commands) {
        try {
            $argList = @($cmd.Args) + @("-c", "import sys; print(sys.executable)")
            $exe = & $cmd.File @argList 2>$null
            if ($LASTEXITCODE -eq 0 -and $exe) {
                return @{File=$cmd.File; Args=$cmd.Args; Exe=$exe.Trim()}
            }
        } catch {}
    }
    return $null
}

$Python = Find-Python
if (-not $Python) {
    Write-Host "[ERROR] Python not found. Please install Python 3.10+ first."
    exit 1
}

Write-Host "[INFO] Python: $($Python.Exe)"
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "[STEP] Creating virtual environment..."
    & $Python.File @($Python.Args) -m venv .venv
}

$VenvPython = Join-Path $Root ".venv\Scripts\python.exe"
Write-Host "[STEP] Upgrading pip..."
& $VenvPython -m pip install --upgrade pip setuptools wheel -i https://pypi.tuna.tsinghua.edu.cn/simple

Write-Host "[STEP] Installing project dependencies..."
& $VenvPython -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

Write-Host "[OK] Dependencies installed."
Write-Host "[INFO] If this server has no Chrome/Edge, extract the runtime package into this same folder."
''',
    )
    write_text(
        DIST_DIR / "start.ps1",
        r'''$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
Set-Location $Root

$Python = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    Write-Host "[ERROR] Missing .venv. Please run 安装依赖.bat first."
    exit 1
}

$OutDir = Join-Path $Root "outputs"
$PidFile = Join-Path $OutDir "service.pid"
$PortFile = Join-Path $OutDir "service.port"
$UseHttps = $true
if ($env:CERT_ENABLE_HTTPS -match "^(0|false|no|off)$") {
    $UseHttps = $false
}
$Scheme = if ($UseHttps) { "https" } else { "http" }
if ($UseHttps) {
    [System.Net.ServicePointManager]::ServerCertificateValidationCallback = { $true }
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $Root "logs") | Out-Null

if (Test-Path $PortFile) {
    $RunningPort = (Get-Content $PortFile -Raw).Trim()
    try {
        $Response = Invoke-WebRequest -UseBasicParsing -Uri "$Scheme://127.0.0.1:$RunningPort/api/me" -TimeoutSec 2
        if ($Response.StatusCode -ge 200) {
            Write-Host "[INFO] Service is already running: $Scheme://127.0.0.1:$RunningPort"
            Start-Process "$Scheme://127.0.0.1:$RunningPort"
            exit 0
        }
    } catch {}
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
    Write-Host "[ERROR] Ports 58000-58010 are all in use."
    exit 1
}

Write-Host "[START] Starting source service on port $Port ..."
$StartInfo = New-Object System.Diagnostics.ProcessStartInfo
$StartInfo.FileName = $Python
$StartInfo.WorkingDirectory = $Root
$StartInfo.Arguments = "-m app.server"
$StartInfo.UseShellExecute = $false
$StartInfo.CreateNoWindow = $true
$StartInfo.EnvironmentVariables["PORT"] = [string]$Port
$StartInfo.EnvironmentVariables["CERT_ENABLE_HTTPS"] = if ($UseHttps) { "1" } else { "0" }
$StartInfo.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"
$StartInfo.EnvironmentVariables["PYTHONUTF8"] = "1"
$Process = [System.Diagnostics.Process]::Start($StartInfo)

Set-Content -Path $PidFile -Value $Process.Id -Encoding ASCII
Set-Content -Path $PortFile -Value $Port -Encoding ASCII

Write-Host "[WAIT] Waiting for service startup..."
$Ready = $false
foreach ($i in 1..120) {
    try {
        $Response = Invoke-WebRequest -UseBasicParsing -Uri "$Scheme://127.0.0.1:$Port/api/me" -TimeoutSec 2
        if ($Response.StatusCode -ge 200) {
            $Ready = $true
            break
        }
    } catch {
        if ($Process.HasExited) { break }
        Start-Sleep -Seconds 1
    }
}

if ($Ready) {
    Write-Host "[OK] Service is ready: $Scheme://127.0.0.1:$Port"
    Start-Process "$Scheme://127.0.0.1:$Port"
    exit 0
}

if ($Process.HasExited) {
    Write-Host "[ERROR] Service exited before ready. Run 诊断启动.bat for details."
    exit 1
}

Write-Host "[WARN] Service is still starting. Opening browser anyway."
Start-Process "$Scheme://127.0.0.1:$Port"
''',
    )
    write_text(
        DIST_DIR / "stop.ps1",
        r'''$Root = $PSScriptRoot
Set-Location $Root
$PidFile = Join-Path $Root "outputs\service.pid"
$PortFile = Join-Path $Root "outputs\service.port"

if (Test-Path $PidFile) {
    $PidText = (Get-Content $PidFile -Raw).Trim()
    if ($PidText) {
        Stop-Process -Id ([int]$PidText) -Force -ErrorAction SilentlyContinue
        Write-Host "[OK] Stop signal sent to process: $PidText"
    }
}
Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
Remove-Item $PortFile -Force -ErrorAction SilentlyContinue
''',
    )
    write_text(
        DIST_DIR / "源码部署说明.txt",
        """证书查询系统 Pro - 无 EXE 源码部署包

一、体积为什么小
本包不包含 PyInstaller exe，也不包含浏览器 runtime，所以体积很小。

二、服务器要求
1. Windows 服务器
2. 已安装 Python 3.10+，推荐 Python 3.12
3. 能访问 pip 源、飞书开放平台、证件查询网站
4. 已安装 Chrome 或 Edge

如果服务器没有 Chrome/Edge，可以把“第2包 runtime”也解压到本目录。

三、部署步骤
1. 解压本源码包。
2. 双击“安装依赖.bat”。
3. 双击“启动系统.bat”。
4. 如启动失败，双击“诊断启动.bat”查看真实错误。
5. 停止服务用“停止系统.bat”。

四、说明
本包带当前 users.json、user_configs.json、security_config.json，会连接同一个飞书多维表。

五、HTTPS 访问
1. 系统默认启用 HTTPS，启动后访问 https://服务器IP:端口。
2. 默认生成自签名证书，浏览器首次访问会提示不受信任，选择继续访问即可。
3. 如需让证书包含公网 IP 或域名，编辑 https_hosts.txt，一行一个 IP/域名。
   如果服务器 IP 变化，请改成新 IP，并删除旧证书后重启。
4. 如要临时退回 HTTP，可设置 CERT_ENABLE_HTTPS=0 后再启动。
""",
    )


def make_zip() -> None:
    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    with zipfile.ZipFile(
        ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        for path in DIST_DIR.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(DIST_DIR))


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def main() -> None:
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    prepare_dist()
    make_zip()
    print(f"path={ZIP_PATH}")
    print(f"size_mb={ZIP_PATH.stat().st_size / 1024 / 1024:.2f}")
    print(f"sha256={file_sha256(ZIP_PATH)}")


if __name__ == "__main__":
    main()
