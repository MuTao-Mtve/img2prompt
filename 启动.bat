@echo off
rem ---------------------------------------------------------------
rem  Launcher for Image2Prompt (Electron shell).
rem  IMPORTANT: keep this file ASCII-only. cmd.exe reads .bat files
rem  with the system ANSI codepage (GBK on Chinese Windows), so any
rem  UTF-8 Chinese text here corrupts the whole script.
rem ---------------------------------------------------------------
setlocal
cd /d "%~dp0"

rem Some shells (IDE / agent terminals) export ELECTRON_RUN_AS_NODE=1,
rem which makes electron.exe run as plain node and fail before the GUI
rem appears. Clear it so the window always opens.
set "ELECTRON_RUN_AS_NODE="

set "ELECTRON=%~dp0node_modules\electron\dist\electron.exe"

if not exist "%ELECTRON%" goto noenv

start "" "%ELECTRON%" "%CD%"
exit /b 0

:noenv
echo.
echo   [!] Missing Electron runtime:
echo       node_modules\electron\dist\electron.exe
echo       Please copy the whole "img2prompt" folder again.
echo.
pause
exit /b 1
