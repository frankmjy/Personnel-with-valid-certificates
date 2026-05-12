@echo off
setlocal enabledelayedexpansion

:: 1. 环境初始化
chcp 65001 >nul
color 0A
title 证书自动化查询系统

cd /d "%~dp0"
set "PORT=58000"
set "FALLBACK_PORT_START=58001"
set "FALLBACK_PORT_END=58010"
if not defined CERT_ENABLE_HTTPS set "CERT_ENABLE_HTTPS=1"
set "SCHEME=https"
if /I "%CERT_ENABLE_HTTPS%"=="0" set "SCHEME=http"
if /I "%CERT_ENABLE_HTTPS%"=="false" set "SCHEME=http"
if /I "%CERT_ENABLE_HTTPS%"=="no" set "SCHEME=http"
set "PYTHON_EXE=runtime\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

echo ==================================================
echo       证书自动化查询系统 v18 (极速启动)
echo ==================================================
echo [STATUS] 正在检查环境...

:: 2. 检查端口占用；若 58000 被其他服务占用，自动换备用端口
set "PORT_MODE="
set "DETECTED_SCHEME="
for /f "tokens=1,2,3 delims=|" %%a in ('"%PYTHON_EXE%" scripts\pick_port.py %PORT% %FALLBACK_PORT_END%') do (
    set "PORT=%%a"
    set "PORT_MODE=%%b"
    set "DETECTED_SCHEME=%%c"
)

if not defined PORT_MODE (
    echo [ERROR] 端口 %PORT% 以及 %FALLBACK_PORT_START%-%FALLBACK_PORT_END% 均不可用。
    pause
    exit /b 1
)

if "%PORT_MODE%"=="running" (
    if defined DETECTED_SCHEME set "SCHEME=%DETECTED_SCHEME%"
    echo [INFO] 系统已在端口 %PORT% 运行，正在呼出浏览器...
    start "" "%SCHEME%://127.0.0.1:%PORT%"
    goto MONITOR
)

if not "%PORT%"=="58000" (
    echo [WARN] 默认端口 58000 已被其他服务占用，将使用备用端口 %PORT%。
)

:: 3. 极速启动后端
if not exist "logs" mkdir "logs"
echo [START] 正在同步启动后端服务...
start "" /b "%PYTHON_EXE%" -m app.server >> logs\server.log 2>&1

:: 4. 动态探活 (最快 1s 响应)
echo [WAIT] 服务协议握手中...
for /l %%i in (1,1,15) do (
    call :IS_CERT_SERVICE %PORT%
    if !errorlevel! equ 0 (
        echo.
        echo [OK] 服务启动完成！
        start "" "%SCHEME%://127.0.0.1:%PORT%"
        goto MONITOR
    )
    <nul set /p "=. "
    timeout /t 1 /nobreak >nul
)

echo.
echo [WARM] 服务启动较慢，请稍后手动刷新网页。
start "" "%SCHEME%://127.0.0.1:%PORT%"

:MONITOR
echo --------------------------------------------------
echo [RUNNING] 系统正常运行中 (端口: %PORT%)
echo [QUIT] 如需退出，请在网页点击 [退出系统]
echo --------------------------------------------------

:LOOP
timeout /t 3 /nobreak >nul
:: 检查退出标记
if exist "outputs\shutdown.flag" (
    echo [EXIT] 接收到退出信号，正在关闭...
    del /f /q "outputs\shutdown.flag" >nul 2>&1
    exit
)
:: 心跳检查
netstat -ano | findstr ":%PORT%" | findstr "LISTENING" >nul
if !errorlevel! neq 0 (
    echo [ERROR] 后端服务已意外停止。
    pause
    exit
)
goto LOOP

:IS_PORT_LISTENING
netstat -ano | findstr ":%~1" | findstr "LISTENING" >nul
if errorlevel 1 (exit /b 1) else (exit /b 0)

:IS_CERT_SERVICE
"%PYTHON_EXE%" scripts\pick_port.py %~1 %~1 | findstr /C:"%~1|running" >nul
if errorlevel 1 (exit /b 1) else (exit /b 0)
