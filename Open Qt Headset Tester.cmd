@echo off
setlocal
set "PYTHONPATH=%~dp0..\..\Agents\.snapshot\workspace-voice-qt-deps"
if not exist "%PYTHONPATH%\PySide6\QtMultimedia.pyd" goto missing
if not exist "C:\Python313\pythonw.exe" goto missing
start "" "C:\Python313\pythonw.exe" -B "%~dp0qt_audio_probe.py"
exit /b %errorlevel%

:missing
echo The Qt headset tester needs its local Python and Qt dependencies.
pause
exit /b 1