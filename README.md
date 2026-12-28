# Proteus

[![Release](https://img.shields.io/github/v/release/ChiragPrasad2006/proteus)](https://github.com/ChiragPrasad2006/proteus/releases/latest)
[![License](https://img.shields.io/github/license/ChiragPrasad2006/proteus)](LICENSE)
[![Release build](https://github.com/ChiragPrasad2006/proteus/actions/workflows/release.yml/badge.svg)](https://github.com/ChiragPrasad2006/proteus/actions/workflows/release.yml)

Proteus is a local-first email workspace that uses your sent-mail style and relevant context to draft and revise messages. It supports multiple accounts and an MCP bridge for agent-assisted drafting.

## Download for Windows

Choose the installer for a Start menu shortcut or the portable ZIP to keep Proteus and its data together. Both run on 64-bit Windows without a separate Python or Node.js installation.

The download links point to the latest stable release. Until the first release is published, [run from source](#run-from-source).

- [Download installer](https://github.com/ChiragPrasad2006/proteus/releases/latest/download/Proteus-Setup-win64.exe)
- [Download portable ZIP](https://github.com/ChiragPrasad2006/proteus/releases/latest/download/Proteus-Portable-win64.zip)
- [SHA256SUMS.txt](https://github.com/ChiragPrasad2006/proteus/releases/latest/download/SHA256SUMS.txt) · [All releases](https://github.com/ChiragPrasad2006/proteus/releases) · [Changelog](CHANGELOG.md)

The Windows builds include Python, the frontend, CPU-only PyTorch and the [MiniLM embedding model](https://huggingface.co/sentence-transformers/all-MiniLM-L12-v2) for local search. You only need to install Ollama and a drafting model separately.

## Quickstart

1. Install [Ollama for Windows](https://ollama.com/download/windows) and pull the default model with `ollama pull qwen3.5:9b`. Model downloads need disk space and internet access.
2. Choose one Windows download.
   - **Installer** — Run setup and launch Proteus from the Start menu.
   - **Portable** — Extract the entire ZIP to a writable folder and run `Proteus.exe`. Keep `portable.flag` and `_internal` beside it.
3. Proteus opens its local workspace at [http://127.0.0.1:8000](http://127.0.0.1:8000). Connect an email account in the workspace and follow the setup prompts.

Installed builds store account data under `%LOCALAPPDATA%\Proteus\local_user_data`. Back up this directory if you need to preserve local data. The portable directory is `local_user_data` beside the executable.

Windows may display a SmartScreen warning for unsigned builds. Verify the download against `SHA256SUMS.txt` from the release before choosing whether to run it.

```powershell
Get-FileHash .\Proteus-Setup-win64.exe -Algorithm SHA256
# For the portable download, use this command instead.
Get-FileHash .\Proteus-Portable-win64.zip -Algorithm SHA256
```

Compare the hash with the entry for the same file in the release checksum list. A matching checksum verifies consistency with that list.

### Updating Proteus

Close Proteus with Ctrl+C in its console and back up your data before upgrading. For an installed copy, run the new installer. For a portable copy, extract the new ZIP into a fresh folder, then copy your backed-up `local_user_data` folder beside the new executable. Keep `portable.flag` in place.

## Accounts and privacy

Proteus keeps account data and learned profiles on the local machine. Connecting a mailbox communicates with your mail provider, and model downloads contact the relevant distribution services. Review drafts and account send settings before sending.

Gmail identity sign-in and mailbox access are separate steps. For a custom Google OAuth client, configure the callback `http://127.0.0.1:8000/api/auth/google/callback` and upload the client JSON through the workspace. Mailbox setup also supports a Google app password where available. Each account has its own profile, contacts, drafts, tokens and search index.

## MCP setup

Start Proteus first, then configure your MCP client to launch the installed or extracted executable with `--mcp`. Use the actual absolute path to the executable in your client configuration.

```json
{
  "mcpServers": {
    "proteus": {
      "command": "C:\\Path\\To\\Proteus.exe",
      "args": ["--mcp"]
    }
  }
}
```

The bridge connects to the local backend at `http://127.0.0.1:8000`. Set `PROTEUS_API_URL` if needed. The five tools draft email, draft replies, revise drafts, manage drafts, and send staged drafts under the account’s send policy. The default policy requires review. See [the MCP contract](mcp_server/SKILL.md).

## Run from source

For development, install Python 3.11, Node.js 20, Ollama, and Windows Inno Setup if building an installer. From the repository root in PowerShell, using your own virtual environment:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r scripts/requirements-release.txt
npm --prefix frontend ci
npm --prefix frontend run build
.\.venv\Scripts\python.exe launcher.py --backend
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). For frontend development, run `npm --prefix frontend run dev` in another terminal. The health endpoint is [http://127.0.0.1:8000/api/health](http://127.0.0.1:8000/api/health).

Set `PROTEUS_MODEL` to use another installed Ollama tag. The running backend exposes its [API reference](http://127.0.0.1:8000/docs) and [MCP client configuration](http://127.0.0.1:8000/api/mcp/client-config).

See [CONTRIBUTING.md](CONTRIBUTING.md) for offline tests and release builds, [SECURITY.md](SECURITY.md) for reporting vulnerabilities, and [LICENSE](LICENSE) for the MIT license.
