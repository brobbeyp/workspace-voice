$ErrorActionPreference = 'Stop'
$appPath = Join-Path $PSScriptRoot 'app.py'
$voicePython = Join-Path $env:LOCALAPPDATA 'WorkspaceVoice/venv/Scripts/python.exe'
if (Test-Path -LiteralPath $voicePython -PathType Leaf) {
    & $voicePython -B $appPath
    exit $LASTEXITCODE
}

$workspace = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$testPackages = Join-Path $workspace 'Agents/.snapshot/workspace-voice-test-deps'
$voicePython = 'C:/Python313/python.exe'
if (!(Test-Path -LiteralPath (Join-Path $testPackages 'sounddevice.py')) -or
    !(Test-Path -LiteralPath (Join-Path $testPackages 'websockets'))) {
    throw 'Install the app dependencies as described in README.md.'
}

$originalPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = $testPackages
    & $voicePython -B $appPath
    exit $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $originalPythonPath
}
