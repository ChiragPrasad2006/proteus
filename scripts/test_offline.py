"""Run the approved offline suite in a disposable copy, including CLI subprocesses."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]

# Loaded by pytest and its child Python processes before importing application code.
GUARD = """
import sys
def offline(event, args):
    # Windows asyncio creates a loopback socket pair for its wake-up pipe.
    if event == 'socket.connect' and sys._getframe(1).f_code.co_name in ('socketpair', '_fallback_socketpair') and args[1][0] in ('127.0.0.1', '::1'):
        return
    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.sendto'):
        raise OSError('Network disabled by Proteus offline test runner')
sys.addaudithook(offline)
"""


def main():
    model = ROOT / "build" / "all-MiniLM-L12-v2"
    if not (model / "model.safetensors").is_file():
        sys.exit("Run python scripts/prepare_model.py once before offline testing.")
    paths = subprocess.check_output([
        "git", "ls-files", "-z", "--", "backend", "mcp_server", "tests",
        ":!tests/test_phase1.py", "eval/*.py", "eval/*.json", ":!eval/results/**",
        "installer/proteus.iss", "Proteus.spec", "launcher.py",
    ], cwd=ROOT).decode().split("\0")
    # Include the new version, module and regressions before their first commit too.
    files = set(filter(None, paths)) | {
        "VERSION", "mcp_server/version.py", "tests/test_standalone_runtime.py", "backend/storage/database.py",
    }
    with tempfile.TemporaryDirectory(prefix="proteus-offline-", ignore_cleanup_errors=True) as tmp:
        work = Path(tmp)
        for rel in files:
            target = work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, target)
        (work / "sitecustomize.py").write_text(GUARD, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(
            ("EMAIL_WRITER_", "PROTEUS_", "GOOGLE_", "HF_", "PYTHON", "PYTEST_")
        )}
        env.update(PROTEUS_EMBEDDING_DIR=str(model),
                   OMP_NUM_THREADS="2", PYTHONPATH=tmp, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", HF_HUB_OFFLINE="1",
                   HF_HOME=str(work / "cache"), SENTENCE_TRANSFORMERS_HOME=str(work / "models"),
                   LOCALAPPDATA=tmp, USERPROFILE=tmp, PYTHONUTF8="1")
        return subprocess.call([sys.executable, "-m", "pytest", "tests/", "-q"], cwd=tmp, env=env)


if __name__ == "__main__":
    sys.exit(main())
