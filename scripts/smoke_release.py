"""Run the release gates without a venv, user profile, mailbox, or model download."""
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, ProxyHandler
from zipfile import ZipFile

from package_release import ROOT, RELEASE, BUNDLE, MAX_BYTES, artifacts, digest

EXE = BUNDLE / "Proteus.exe"
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
TOOLS = ["proteus_draft_email", "proteus_draft_reply", "proteus_manage_draft",
         "proteus_send_draft", "proteus_tweak_draft"]


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def clean_env(work):
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE")}
    env.update(PATH=str(Path(env["WINDIR"]) / "System32"), USERPROFILE=str(work),
               LOCALAPPDATA=str(work), APPDATA=str(work), TEMP=str(work), TMP=str(work),
               HF_HUB_OFFLINE="1", OMP_NUM_THREADS="2", EMAIL_WRITER_OLLAMA_URL="http://127.0.0.1:1")
    return env


def mcp(work, env):
    with subprocess.Popen([EXE, "--mcp"], env=env, cwd=work, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as proc:
        watchdog = threading.Timer(90, proc.kill)
        watchdog.start()

        def rpc(method, request_id=None, **params):
            msg = dict(jsonrpc="2.0", method=method, params=params)
            if request_id:
                msg["id"] = request_id
            proc.stdin.write(json.dumps(msg).encode() + b"\n")
            proc.stdin.flush()
            if request_id:
                raw = proc.stdout.readline()
                require(raw.startswith(b"{"), f"Unexpected MCP stdout: {raw[:160]!r}")
                reply = json.loads(raw)
                require(reply.get("jsonrpc") == "2.0" and reply.get("id") == request_id
                        and "result" in reply, f"Invalid MCP response: {reply}")
                return reply["result"]

        try:
            result = rpc("initialize", 1, protocolVersion="2025-06-18", capabilities={},
                         clientInfo=dict(name="offline", version="1"))
            require(result["serverInfo"]["version"] == VERSION, "Wrong MCP version")
            rpc("notifications/initialized")
            names = sorted(tool["name"] for tool in rpc("tools/list", 2)["tools"])
            require(names == TOOLS, f"Unexpected MCP tools: {names}")
            proc.stdin.close()
            extra = proc.stdout.read()
            require(proc.wait(timeout=15) == 0 and not extra, f"MCP shutdown or extra output: {extra!r}")
            print(f"MCP {VERSION} initialized, 5 tools, clean stdout")
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()


def backend(work, env, exe=EXE, *, portable=False):
    with socket.socket() as check:
        check.bind(("127.0.0.1", 8000))  # Never accept another instance's responses.
    client = build_opener(ProxyHandler({}))

    def fetch(path, *, post=False):
        try:
            response = client.open("http://127.0.0.1:8000" + path, data=b"" if post else None,
                                   timeout=180 if post else 10)
        except HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code} for {path}: {exc.read()[:500]!r}") from exc
        with response:
            require(response.status == 200, f"HTTP {response.status} for {path}")
            return response.read()

    with subprocess.Popen([exe, "--backend"], env=env, cwd=work) as proc:
        try:
            deadline = time.monotonic() + 150
            while True:
                require(proc.poll() is None, f"Backend exited with {proc.returncode}")
                try:
                    health = json.loads(fetch("/api/health"))
                    break
                except (URLError, TimeoutError):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.5)
            require(health["status"] == "ok" and health["version"] == VERSION, "Wrong backend version")
            expected = (exe.parent if portable else work / "Proteus") / "local_user_data"
            # GitHub's Windows runner uses an 8.3 alias (RUNNER~1) for TEMP.
            # Compare filesystem identities before seeding the disposable profile.
            actual = Path(health["local_user_data_dir"])
            require(actual.samefile(expected), f"Wrong data path: {actual} vs {expected}")
            require(health["sentence_transformer"]["cache_ready"], "Bundled MiniLM model missing")
            require(b'id="root"' in fetch("/"), "Missing SPA root")
            config = json.loads(fetch("/api/mcp/client-config"))
            require(config["skill_md_content"].strip() and Path(config["command"]).samefile(exe),
                    "Missing bundled MCP contract or incorrect command")
            print(f"HTTP 200 /api/health (v{VERSION}), / and /api/mcp/client-config")
            # Only seed the disposable profile, after confirming the path above.
            fetch("/api/onboarding/demo-seed", post=True)
            indexed = json.loads(fetch("/api/retrieval/reindex", post=True))
            require(indexed["indexed_count"] == 18, "Unexpected demo index size")
            print("Offline CPU MiniLM + LanceDB indexed 18 synthetic messages")
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=15)


def verify_files(work):
    sums = (RELEASE / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines()
    expected = []
    for original, alias in artifacts(VERSION):
        for path in (original, alias):
            size = path.stat().st_size
            require(0 < size < MAX_BYTES, f"Invalid size for {path}")
            line = f"{digest(path)}  {path.name}"
            print(f"{size} bytes  {line}")
            expected.append(line)
        require(expected[-1][:64] == expected[-2][:64], "Release alias mismatch")
    require(sorted(sums) == sorted(expected), "Invalid SHA256SUMS.txt")
    portable = work / "Portable Proteus"
    with ZipFile(RELEASE / "Proteus-Portable-win64.zip") as archive:
        for item in ("Proteus.exe", "portable.flag", "README-PORTABLE.txt", "_internal/VERSION",
                     "_internal/frontend/dist/index.html", "_internal/mcp_server/SKILL.md",
                     "_internal/backend/fixtures/demo_sent_emails.json",
                     "_internal/models/all-MiniLM-L12-v2/model.safetensors"):
            archive.getinfo(item)
        require(archive.read("_internal/VERSION").decode().strip() == VERSION, "Wrong ZIP version")
        require(not any({"tests", "__pycache__", "eval", "local_user_data"} & set(Path(item).parts)
                        for item in archive.namelist()), "Unexpected test or user data in ZIP")
        archive.extractall(portable)  # Reading every member also checks its CRC.
    print("Checking extracted portable release", flush=True)
    backend(work, clean_env(work), portable / "Proteus.exe", portable=True)


def main():
    require(not (BUNDLE / "portable.flag").exists(), "Portable marker in installer payload")
    with tempfile.TemporaryDirectory(prefix="proteus-smoke-") as temp:
        work = Path(temp)
        env = clean_env(work)
        print("Clean PATH =", env["PATH"], flush=True)
        mcp(work, env)
        backend(work, env)
        verify_files(work)


if __name__ == "__main__":
    main()
