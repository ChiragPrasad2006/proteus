# Contributing

## Development

Use Python 3.11 and Node.js 20 on Windows for the release workflow. See [README.md](README.md) for environment setup. Install dependencies with `scripts/requirements-release.txt` for CPU-only PyTorch and packaging tools. Install Inno Setup 6 to build the installer.

Use synthetic fixtures for tests. Never connect a real mailbox or send real email in tests or CI. Keep credentials, account data, model weights, and generated release artifacts out of commits.

## Verify changes

Prepare the pinned MiniLM snapshot once before disconnecting. The test runner copies the tracked application, synthetic fixtures and approved tests into a temporary workspace and blocks outbound Python sockets. It excludes `tests/test_phase1.py` and keeps evaluation outputs and account data outside the checkout.

```powershell
$Python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $Python scripts/prepare_model.py
.\scripts\test_offline.ps1 -PythonExe $Python
npm --prefix frontend run lint
npm --prefix frontend run build
```

For a Windows release build, ensure `ISCC.exe` is installed, then run

```powershell
.\scripts\build_installer.ps1 -PythonExe $Python
& $Python scripts/smoke_release.py
```

The build also accepts `-SkipFrontend` when the frontend has already been built. Run `python scripts/build_icon.py` after updating the artwork. The smoke test needs port 8000 free. It checks MCP, the bundled frontend and API, and offline search in both the installer payload and the extracted ZIP. Release artifacts are written to `release/`.

## Releases

Update `VERSION` and the changelog, commit the release changes, and make sure they are on `main`. The release workflow runs on version tags and supports manual dispatch with a version input. A local helper runs checks before tagging and pushing.

```powershell
.\scripts\publish_release.ps1 -PythonExe $Python
```

The helper tags and pushes after successful verification. If CI publishing fails, consult the helper’s `-PublishLocal` option for an already pushed matching tag. Local publishing requires the GitHub CLI and an authenticated account with release access.

## Pull requests

Describe the change, list checks run, and mention any limitations. Use synthetic examples in issues and pull requests. Report security vulnerabilities privately using [SECURITY.md](SECURITY.md).
