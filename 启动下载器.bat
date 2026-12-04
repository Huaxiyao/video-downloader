@echo off
cd /d "%~dp0"
chcp 65001 >nul
title Bilibili - Douyin Video Downloader
set PYTHONUTF8=1
python server.py %*
echo.
echo Server stopped. Press any key to close this window...
pause >nul
