"""Build a portable archive without adding a portable marker to the installer tree."""
import hashlib
from pathlib import Path
import shutil
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "release"
BUNDLE = ROOT / "dist" / "Proteus"
MAX_BYTES = 1800 * 1024**2  # Leave headroom below the 2 GiB upload limit.
README = """Proteus for Windows x64

Extract this entire archive to a writable folder. Keep portable.flag, Proteus.exe
and _internal together. You do not need Python or Node.js.

Install Ollama from https://ollama.com/download/windows and run
    ollama pull qwen3.5:9b
Start Ollama, then run Proteus.exe. Your browser opens http://127.0.0.1:8000.
The MiniLM model for semantic search is included and runs on CPU.

Your private mail and settings live in local_user_data beside Proteus.exe.
Back up that directory before upgrading. Never redistribute it.
https://github.com/ChiragPrasad2006/proteus
"""


def digest(path):
    with path.open("rb") as stream:
        h = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
        return h.hexdigest()


def artifacts(version):
    for kind, suffix in (("Setup", "exe"), ("Portable", "zip")):
        yield (RELEASE / f"Proteus-{kind}-v{version}-win64.{suffix}",
               RELEASE / f"Proteus-{kind}-win64.{suffix}")


def main():
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    installer, portable = artifacts(version)
    if not installer[0].is_file() or not (BUNDLE / "Proteus.exe").is_file():
        raise FileNotFoundError("Build the frozen app and installer first.")
    with ZipFile(portable[0], "w", ZIP_DEFLATED, compresslevel=3) as archive:
        archive.write(BUNDLE / "Proteus.exe", "Proteus.exe")
        archive.write(ROOT / "LICENSE", "LICENSE")
        archive.writestr("portable.flag", "")
        archive.writestr("README-PORTABLE.txt", README.replace("\n", "\r\n"))
        for path in sorted((BUNDLE / "_internal").rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(BUNDLE))

    lines = []
    for original, alias in (installer, portable):
        if not 0 < original.stat().st_size < MAX_BYTES:
            raise ValueError(f"Invalid release size for {original.name}")
        shutil.copyfile(original, alias)
        for path in (original, alias):
            line = f"{digest(path)}  {path.name}"
            print(f"{path.stat().st_size} bytes  {line}")
            lines.append(line)
    (RELEASE / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")


if __name__ == "__main__":
    main()
