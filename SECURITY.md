# Security policy

## Reporting a vulnerability

Use [GitHub’s private vulnerability reporting](https://github.com/ChiragPrasad2006/proteus/security/advisories/new) if available. If it is unavailable, open a minimal issue requesting a private contact channel without including exploit details or sensitive information.

Include the affected version, Windows version, impact, and steps to reproduce using synthetic data. Never attach mailbox contents, app passwords, OAuth tokens, or local account databases.

## Safe operation

- Keep the backend bound to the loopback address unless you have independently secured access.
- Review account send policies before enabling automatic sending.
- Protect the local data directory and backups with Windows account access controls.
- Download releases from the official repository and compare SHA-256 checksums.
- Revoke exposed credentials with your email provider and rotate affected app passwords or tokens.
