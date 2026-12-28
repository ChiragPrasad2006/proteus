"""Run just the packaged MCP gate, without invoking any tools."""
from pathlib import Path
import tempfile

from smoke_release import clean_env, mcp

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        mcp(work, clean_env(work))
