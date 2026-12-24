@echo off
setlocal
set "VOICE_APP=%~dp0app.py"
set "VOICE_PYTHON=%LOCALAPPDATA%\WorkspaceVoice\venv\Scripts\pythonw.exe"
if exist "%VOICE_PYTHON%" goto launch

set "VOICE_PYTHON=C:\Python313\pythonw.exe"
set "PYTHONPATH=%~dp0..\..\Agents\.snapshot\workspace-voice-test-deps"
if not exist "%VOICE_PYTHON%" goto missing
if not exist "%PYTHONPATH%\sounddevice.py" goto missing

:launch
start "" "%VOICE_PYTHON%" -B "%VOICE_APP%"
if errorlevel 1 goto failed
exit /b 0

:missing
echo Workspace Voice needs Python and its audio dependencies. See README.md.
pause
exit /b 1

:failed
echo Workspace Voice could not start. See README.md.
pause
exit /b 1
