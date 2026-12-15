@echo off
REM Double-click to start the "Ask Pepper" Q&A game: turns on the hotspot,
REM waits for Pepper, then runs the game. See start_pepper_qa.ps1.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_pepper_qa.ps1" %*
pause
