[CmdletBinding()]
param(
    [string]$PythonExe = 'python',
    [switch]$PublishLocal
)

$ErrorActionPreference = 'Stop'
$repository = 'ChiragPrasad2006/proteus'

function Invoke-Checked {
    param([string]$Command, [string[]]$Arguments)
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Command failed with exit code $LASTEXITCODE" }
}

Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    $version = (Get-Content VERSION -Raw).Trim()
    if ($version -cnotmatch '^[0-9]+\.[0-9]+\.[0-9]+(-(alpha|beta|rc)(\.?[0-9]+)?)?$') {
        throw "Invalid VERSION: $version"
    }
    $tag = "v$version"
    $ref = "refs/tags/$tag"
    $commit = Invoke-Checked git @('rev-parse', 'HEAD')
    if (Invoke-Checked git @('status', '--porcelain', '--untracked-files=no')) {
        throw 'Commit tracked changes before preparing a release.'
    }

    $remote = Invoke-Checked git @('remote', 'get-url', '--push', 'origin')
    if ($remote -notmatch '^(https://github\.com/|git@github\.com:|ssh://git@github\.com/)ChiragPrasad2006/proteus(\.git)?$') {
        throw "Expected origin to push to $repository"
    }
    $refs = @(Invoke-Checked git @('ls-remote', $remote, $ref, "$ref^{}"))
    if ($PublishLocal) {
        if (!$refs -or ($refs[-1] -split '\s+')[0] -ne $commit) {
            throw "Local publishing requires the remote tag $tag at HEAD."
        }
        $releases = Invoke-Checked gh @('api', '--paginate', "repos/$repository/releases", '--jq', '.[] | .tag_name')
        if ($releases -contains $tag) { throw "Release $tag already exists" }
    } elseif ($refs) {
        throw "Remote tag $tag already exists."
    }

    Invoke-Checked $PythonExe @('scripts/prepare_model.py')
    .\scripts\test_offline.ps1 -PythonExe $PythonExe
    if ($LASTEXITCODE -ne 0) { throw 'Offline tests failed.' }
    Invoke-Checked npm.cmd @('--prefix', 'frontend', 'ci')
    Invoke-Checked npm.cmd @('--prefix', 'frontend', 'run', 'lint')
    Invoke-Checked npm.cmd @('--prefix', 'frontend', 'run', 'build')
    .\scripts\build_installer.ps1 -PythonExe $PythonExe -SkipFrontend
    if ($LASTEXITCODE -ne 0) { throw 'Installer build failed.' }
    Invoke-Checked $PythonExe @('scripts/smoke_release.py')

    if ($PublishLocal) {
        $releaseArgs = @(
            'release', 'create', $tag, '--repo', $repository, '--verify-tag', '--generate-notes',
            "release/Proteus-Setup-$tag-win64.exe", 'release/Proteus-Setup-win64.exe',
            "release/Proteus-Portable-$tag-win64.zip", 'release/Proteus-Portable-win64.zip',
            'release/SHA256SUMS.txt'
        )
        if ($version.Contains('-')) { $releaseArgs += '--prerelease' }
        Invoke-Checked gh $releaseArgs
    } else {
        Invoke-Checked git @('tag', $tag, $commit)
        Invoke-Checked git @('push', 'origin', $ref)
    }
} finally {
    Pop-Location
}
