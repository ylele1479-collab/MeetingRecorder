chcp 65001 >nul
@echo off
rem MeetingRecorder console helper (ASCII only on purpose).
rem Usage: run.bat --selftest | --stop | --manual | --strict
setlocal
set "PYW=python.exe"
set "APP=%~dp0meeting_recorder.py"
"%PYW%" "%APP%" %*
endlocal
