@echo off
title FailZoneBot
echo.
echo  FailZoneBot is now deployed on the VPS.
echo.
echo    Service:  failzone-bot.service  (user failzonebot)
echo    Folder:   /opt/failzone-bot
echo    Host:     YOUR_VPS_IP
echo.
echo  The Windows copy was stopped during the migration so that posts are not duplicated.
echo.
echo  To check it on the VPS:
echo    ssh root@YOUR_VPS_IP "systemctl status failzone-bot --no-pager"
echo    ssh root@YOUR_VPS_IP "journalctl -u failzone-bot -n 50 --no-pager"
echo    ssh root@YOUR_VPS_IP "tail -n 50 /opt/failzone-bot/bot.log"
echo.
echo  If you really want to run this Windows copy again, first stop the VPS service:
echo    ssh root@YOUR_VPS_IP "systemctl stop failzone-bot"
echo  and then run:  start_bot.local.bat
echo.
echo  Do NOT run both copies at the same time - they would send the same clips twice.
echo.
pause
