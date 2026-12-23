@echo off
cd /d "%~dp0"
title FailZoneBot
echo Activating virtual environment...
call myenv\Scripts\activate
if errorlevel 1 (
    echo Could not activate myenv.
    pause
    exit /b 1
)

rem The bot sends to Telegram through Clash Verge on 127.0.0.1:7897.
rem If that port is not listening, start Clash Verge and give it a few seconds.
powershell -NoProfile -Command "try { $c = New-Object System.Net.Sockets.TcpClient; $c.Connect('127.0.0.1',7897); $c.Close(); exit 0 } catch { exit 1 }"
if errorlevel 1 (
    echo Proxy 127.0.0.1:7897 is not running. Starting Clash Verge...
    if exist "C:\Program Files\Clash Verge\clash-verge.exe" (
        start "" "C:\Program Files\Clash Verge\clash-verge.exe"
        timeout /t 15 /nobreak >nul
    ) else (
        echo Clash Verge not found in "C:\Program Files\Clash Verge".
        echo Start your proxy on 127.0.0.1:7897 or update config.json.
    )
)

echo Starting FailZoneBot...
python -u failzone_bot.py
echo Bot stopped with exit code %errorlevel%.
pause
