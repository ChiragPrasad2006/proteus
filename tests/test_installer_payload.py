"""The installer must ship the complete frozen tree and no loose source."""
from pathlib import Path


def test_backend_payload():
    root = Path(__file__).resolve().parents[1]
    installer = (root / "installer/proteus.iss").read_text(encoding="utf-8")
    spec = (root / "Proteus.spec").read_text(encoding="utf-8")
    files = installer.split("[Files]")[1].split("[Icons]")[0]
    assert r'Source: "..\dist\Proteus\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs' in files
    assert r"..\backend" not in files
    assert "COLLECT(" in spec and "exclude_binaries=True" in spec
    for resource in ("backend/fixtures/demo_sent_emails.json", "frontend/dist", "VERSION", "mcp_server/SKILL.md"):
        assert resource in spec
        assert (root / resource).exists() or resource == "frontend/dist"
