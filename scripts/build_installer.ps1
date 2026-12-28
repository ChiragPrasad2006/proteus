[CmdletBinding()]
param(
    [string]$PythonExe = 'python',
    [switch]$SkipFrontend
)

$ErrorActionPreference = 'Stop'
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $version = (Get-Content VERSION -Raw).Trim()
    if ($version -cnotmatch '^([0-9]+\.[0-9]+\.[0-9]+)(-(alpha|beta|rc)(\.?[0-9]+)?)?$') {
        throw "Invalid VERSION: $version"
    }
    $fileVersion = "$($Matches[1]).0"
    $iscc = @(
        (Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    ) | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
    if (!$iscc) { throw 'Install Inno Setup 6 with winget install JRSoftware.InnoSetup' }

    & $PythonExe -c "import torch, struct, sys; sys.exit(0 if torch.version.cuda is None and '+cpu' in torch.__version__ and struct.calcsize('P') == 8 else 1)"
    if ($LASTEXITCODE) { throw 'Use a 64-bit environment with CPU-only torch from scripts/requirements-release.txt.' }
    if (!$SkipFrontend) {
        npm.cmd --prefix frontend run build
        if ($LASTEXITCODE) { throw 'Frontend build failed' }
    }
    if (!(Test-Path frontend/dist/index.html)) { throw 'Missing built frontend' }

    $info = (Get-Content assets/version_info.template -Encoding utf8 -Raw).Replace('@NUMERIC@', $fileVersion.Replace('.', ', ')).Replace('@FILE@', $fileVersion).Replace('@VERSION@', $version)
    [IO.File]::WriteAllText((Join-Path $PWD 'assets/version_info.txt'), $info, [Text.UTF8Encoding]::new($false))
    # The icon and wizard bitmaps are tracked. Regenerate only when missing.
    if (!(Test-Path assets/proteus.ico) -or !(Test-Path assets/wizard_small.bmp) -or !(Test-Path assets/wizard_sidebar.bmp)) {
        & $PythonExe scripts/build_icon.py
        if ($LASTEXITCODE) { throw 'Icon generation failed' }
    }

    & $PythonExe scripts/prepare_model.py
    if ($LASTEXITCODE) { throw 'MiniLM preparation failed' }
    & $PythonExe -m PyInstaller --noconfirm --distpath dist Proteus.spec
    if ($LASTEXITCODE) { throw 'PyInstaller failed' }

    if (Test-Path -LiteralPath 'dist/Proteus/portable.flag') { throw 'Portable marker in installer payload' }
    & $iscc /Qp "/DMyAppVersion=$version" installer/proteus.iss
    if ($LASTEXITCODE) { throw 'Inno Setup failed' }
    & $PythonExe scripts/package_release.py
    if ($LASTEXITCODE) { throw 'Portable archive or checksum generation failed' }
} finally {
    Pop-Location
}
