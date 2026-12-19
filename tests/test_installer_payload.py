"""Check Inno source patterns against runtime files and generated artifacts."""
from fnmatch import fnmatchcase
from pathlib import Path
import re


def test_backend_payload():
    root = Path(__file__).resolve().parents[1]
    script = (root / "installer/proteus.iss").read_text(encoding="utf-8")
    rules = [line for line in script.splitlines() if line.startswith('Source: "..\\backend\\')]

    def bundled(name):
        for rule in rules:
            pattern = rule.split('"')[1].split('\\')[-1]
            excludes = re.search(r'Excludes: "([^"]+)"', rule)
            if fnmatchcase(name.split('\\')[-1], pattern) and not any(
                fnmatchcase(name, '*' + mask) for mask in (excludes[1].split(',') if excludes else [])
            ):
                return True
        return False

    assert bundled(r"connectors\gmail_connector.py")
    assert bundled(r"fixtures\demo_sent_emails.json")
    assert not bundled(r"connectors\__pycache__\gmail_connector.cpython-310.pyc")
    assert not bundled("debug.log")
