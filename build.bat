@echo off
chcp 65001 >nul
rem Build standalone MeetingRecorder.exe (ASCII only on purpose).
rem Requires Python 3.10+ on PATH with pyinstaller, imageio-ffmpeg, psutil.
setlocal
cd /d "%~dp0"
python -m pip install --disable-pip-version-check pyinstaller imageio-ffmpeg psutil
if errorlevel 1 goto :fail
python -m PyInstaller --noconfirm --clean --onefile --noconsole --name MeetingRecorder --icon assets\icon.ico --collect-binaries imageio_ffmpeg --distpath dist --workpath build --specpath build meeting_recorder.py
if errorlevel 1 goto :fail
echo BUILD_OK: dist\MeetingRecorder.exe
python dist\MeetingRecorder.exe --selftest
if errorlevel 1 goto :fail
echo SELFTEST_OK
goto :end
:fail
echo BUILD_FAILED
exit /b 1
:end
endlocal
