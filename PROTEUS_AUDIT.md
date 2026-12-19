# Proteus mailbox unlock and security review

## OAuth unlock loop root cause

The original code at commit `3b9534f` completed a successful identity login. The browser followed the success redirect and correctly displayed the lock again.

1. `frontend/src/components/auth/MailboxSetupGate.tsx:71` called the same start endpoint as ordinary Google sign-in. `backend/main.py:1081` requested only the three identity scopes from `backend/config.py:171`. The offline URL test showed both Gmail permissions missing.
2. `backend/main.py:1142-1155` looked up the email, wrote an identity token to `google_identity.json`, ignored save failures, and redirected to success. The identity helper at `backend/main.py:1053-1070` left existing mailbox flags unchanged and created locked identities. The connector factory at `backend/connectors/factory.py:78-96` ignored tokens lacking the required Gmail scope.
3. `frontend/src/pages/WorkspacePage.tsx:135-140` selected the returned ID. The API mapped `mailbox_connected` at `frontend/src/lib/api.ts:286`. The gate at `WorkspacePage.tsx:108` therefore remained locked. The original Google case reproduced on the same account. Both other providers passed the same-email success test before changes.

### Current flow

The selected account travels from `MailboxSetupGate.tsx:72` through `frontend/src/lib/api.ts:520` to `backend/main.py:1127-1149`. Only a targeted Google unlock adds Gmail read and send access. The stored flow retains its PKCE verifier and redirect URI. The connector at `backend/connectors/gmail_connector.py:144` exchanges the code against the HTTPS token endpoint. The mock exercised the exact HTTP loopback redirect and S256 without enabling insecure transport or relaxing scope checks. A partial grant failed closed. The original successful bounce did not require a transport, verifier, state, or redirect failure.

The callback at `backend/main.py:1184-1196` checks permissions and offline access. The shared completion path at `backend/main.py:1104-1124` checks the email against the requested account, saves credentials, sets the flag, selects the account and queues first sync. Gmail uses the account's `oauth_tokens/gmail_token.json` for both reads and sends (`backend/connectors/factory.py:79-88`). Account lookup and update live at `backend/storage/account_manager.py:214,265`. The account list at `backend/main.py:1586` returns the flag. The store at `frontend/src/stores/useAppStore.ts:94` and workspace at `WorkspacePage.tsx:135-152` hydrate that selection. The gate relies on the flag, without opening credentials in the browser.

## Audit findings

Line numbers below refer to the fixed files. Test filenames are relative to tests/ unless otherwise indicated.

| Severity | Component (file:line) | Verified issue | Fix and regression test |
|---|---|---|---|
| High | backend/main.py:1135,1185 | Google unlock requested only identity scopes and returned success while locked | Separate targeted consent and verify both scopes. test_mailbox_oauth.py:64,107,145 |
| High | backend/main.py:1084,1096 | Expiry depended on another start. A Zoho state at the Google callback raised a missing-flow error | Consume once under lock, check provider and age at callback. test_mailbox_oauth.py:64,88,114 |
| High | backend/main.py:1104,1438,1581 | Selecting another email changed accounts. Google ignored token-save errors and other providers set the flag before saving | Bind the original ID and persist before unlock. test_mailbox_oauth.py:88 |
| Medium | backend/main.py:1069 | Identity login could overwrite an already connected provider | Preserve the verified provider. test_mailbox_oauth.py:131 |
| High | backend/main.py:1233 and backend/connectors/gmail_connector.py:80,170 | Google client and token files exposed plaintext secrets | Vault-protect uploads and token writes including refresh. Read legacy JSON for compatibility. test_mailbox_oauth.py:64,125 |
| Medium | backend/main.py:1212 and backend/connectors/gmail_connector.py:108 | Invalid web clients were saved and malformed files caused unhandled errors | Check Google endpoints, client fields and redirect. Return actionable errors. test_mailbox_oauth.py:119,139 |
| Medium | frontend/src/pages/WorkspacePage.tsx:138,402 | Locked workspace dropped callback errors | Display safe reasons in the gate. scripts/check_mailbox_gate.py:38 checks failure, retry and success in Chromium |
| High | backend/main.py:786,1444,1782,2606 and backend/mcp_bridge.py:356 | Empty or duplicate headers could select a mailbox. Zoho attempted connection before validating the account | Share header validation and reject mismatched Zoho emails before connecting. test_proteus_accounts.py:286-306 |
| High | frontend/src/stores/useAppStore.ts:80,94,220 | Account changes retained private state and global Auto-Send consent | Reset on selection changes and discard legacy persisted consent. frontend/scripts/account-isolation.test.mjs |
| High | backend/main.py:1274,1480 | Onboarding processed messages before credential storage. Zoho also published a connected flag on save failure | Store secrets first. test_mailbox_oauth.py:155,172 |
| High | backend/storage/secret_vault.py:57,147 | A copied Windows blob opened in another mailbox. Fernet received invalid key encoding and corrupt keys were overwritten | Bind new DPAPI blobs to the account ID and validate Fernet keys. test_mailbox_integrity.py:20,28,114 |
| High | mcp_server/proteus_mcp.py:273 and backend/automation/style_learner.py:40 | SDK coercion accepted non-boolean confirmation. A changed envelope could bypass recipient approval after reload | Require StrictBool and compare the approved envelope at reload. test_proteus_mcp.py:1459,2289 |
| High | backend/mcp_bridge.py:74,159,551,907,930 | Validation echoed inputs, account labels exposed addresses, replies exposed inbox subjects and Black Box drafts retained recipients | Sanitize validation and labels, mask reply subjects and remove Black Box recipients. test_proteus_mcp.py:1483,1496,1790,1823 |
| High | backend/storage/profile_store.py:791 | Concurrent partial settings writes could restore full_auto | Update supplied settings atomically in SQLite. test_mailbox_integrity.py:102 |
| High | backend/connectors/gmail_app_password.py:49, zoho_connector.py:138, imap_mbox.py:352 | Mail transports lacked explicit certificate-verifying contexts | Supply default verified TLS contexts. test_mailbox_integrity.py:53 |
| Low | backend/connectors/gmail_app_password.py:95 | Gmail Sent requested RFC822 on a read-only folder | Use BODY.PEEK[] consistently. test_mailbox_integrity.py:36 |
| Medium | backend/auth/microsoft_oauth.py:184 and backend/auth/zoho_oauth.py:214 | Refresh accepted malformed grants, exposed response details or lost a refresh token on blank rotation | Validate access token and lifetime, preserve prior refresh token. test_mailbox_integrity.py:69,78 |
| Medium | backend/ingestion/initial_sync.py:273 | Synchronous sync allowed a duplicate entry | Register the synchronous worker until cleanup. test_mailbox_integrity.py:84 |
| Medium | installer/proteus.iss:41 | Broad backend wildcard and ineffective excludes admitted cache and development files | Include Python sources and the required demo fixture. test_installer_payload.py:7 and compiler file list |

## Verification boundaries

- All mailbox and provider activity was simulated. The server tests use real local token serialization and the browser test uses intercepted responses. No live provider account, real send, or installation on a clean machine was exercised.
- The protected root files and directories were excluded from the pytest copy. The frontend under frontend/src is separate from the excluded top-level source directory. No packages or database schemas changed.
- Legacy Google JSON is accepted on read. Existing files were not migrated in place. Legacy DPAPI blobs retain their previous Windows-user scope until rewritten. Account selection is local routing. Omitting the header preserves the application's active-account fallback.
- Standard MCP exposes generated drafts and delivery metadata by design. Tests check specific private inputs and error paths. They cannot guarantee a generative model will never repeat source text.
- The GUI launcher still expects the configured external Python environment at launcher.py:42,415. The frozen stdio MCP entry point runs independently.

## Verification results

| Check | Result |
|---|---|
| Python 3.10, pytest 8.4.2, `D:\MLops\.venv\Scripts\python.exe -m pytest tests/ -q` | 376 passed in 87.97 seconds. One Starlette warning about the deprecated AnyIO BlockingPortal alias. The temporary copy omitted the protected test and project configuration. A Python socket guard blocked outbound connections while permitting internal socket pairs. |
| `npm --prefix frontend run lint` | oxlint exited 0 with zero warnings and zero errors |
| `npm --prefix frontend run build` | TypeScript and Vite succeeded. The final installer build transformed 2,197 modules in 452 ms. |
| `node --test frontend/scripts/account-isolation.test.mjs` | 3 passed |
| `scripts/check_mailbox_gate.py` | Offline Chromium gate, upload, failed request, callback notice and workspace success passed |
| `scripts/build_installer.ps1` | PyInstaller completed with hidden-import warnings. Inno Setup compiled release/Proteus-Setup-1.0.0.exe (47,889,372 bytes). The file list included the backend, demo data fixture, compiled UI, MCP skill and executable without bytecode. |
| `scripts/check_packaged_mcp.py` | Protocol 2025-06-18 initialized, all five tool names matched, exit 0 with no extra stdout or stderr. The check waits for each response before closing stdin. |
