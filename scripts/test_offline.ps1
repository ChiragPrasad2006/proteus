param([string]$PythonExe = 'python')
$ErrorActionPreference = 'Stop'
& $PythonExe "$PSScriptRoot\test_offline.py"
if ($LASTEXITCODE) { throw "Offline pytest failed ($LASTEXITCODE)" }
