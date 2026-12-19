"""Check the packaged local stdio server without invoking any mailbox tools."""
from pathlib import Path
import subprocess, json, tempfile
messages = [
    dict(id=1, method="initialize", params=dict(protocolVersion="2025-06-18", capabilities={}, clientInfo=dict(name="offline", version="1"))),
    dict(method="notifications/initialized"),
    dict(id=2, method="tools/list", params={}),
]
with tempfile.TemporaryDirectory() as cwd:
    proc = subprocess.Popen([str((Path(__file__).resolve().parents[1] / "dist/Proteus.exe")), "--mcp"], cwd=cwd,
                           stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    import threading
    timeout = threading.Timer(45, proc.kill)
    timeout.start()
    try:
        for msg in messages:
            proc.stdin.write(json.dumps(dict(jsonrpc="2.0", **msg))+"\n")
            proc.stdin.flush()
            if "id" in msg:
                line = proc.stdout.readline()
                response = json.loads(line)
                assert response["id"] == msg["id"] and response["jsonrpc"] == "2.0"
                if msg["id"] == 1:
                    print("initialized", response["result"]["protocolVersion"])
                else:
                    names = sorted(t["name"] for t in response["result"]["tools"])
                    print(names)
                    assert names == ["proteus_draft_email","proteus_draft_reply","proteus_manage_draft","proteus_send_draft","proteus_tweak_draft"]
        stdout,stderr = proc.communicate(timeout=15)
        print("exit",proc.returncode,"extra stdout", repr(stdout),"stderr",repr(stderr))
        assert proc.returncode == 0 and not stdout
    finally:
        timeout.cancel()
        if proc.poll() is None:
            proc.kill()
