# Security policy

## Reporting a vulnerability

Use **Security → Report a vulnerability** on the [GitHub repository](https://github.com/rajatrsrivastav/dvrnest/security) if private reporting is available. Otherwise open a public issue asking the maintainer for a private contact channel. Leave out the vulnerability details until a private channel is available.

Include the affected revision, platform, observed behavior, impact and a minimal reproduction using synthetic data. Omit live addresses, credentials, cookies, tokens, footage, databases and unfiltered logs. Do not test against anyone else's recorder.

## Deployment boundaries

- Run the server under a dedicated, unprivileged account on a trusted machine. Keep the recorder on a private network and use a live-view-only device account unless you explicitly need read-only archive access. Never grant recorder administration rights to the dashboard.
- Use the built-in loopback binding. Finish initial setup locally. Restrict any private remote access to intended operators. Grant each person a separate dashboard account. A viewer can see every channel and download local evidence. Only administrators can change settings, manage users, acknowledge alerts and request DVR archive excerpts.
- Keep the data directory, Keychain and backups private. The fallback encryption key lives alongside local state. A user with access to both can recover secrets.
- Review notification destinations before enabling them. Disabling a destination does not recall previously delivered snapshots.
- If a secret leaks, stop the service, revoke or rotate the affected secret through its provider and confirm the replacement before restarting. Never retry rejected DVR credentials automatically.

## Access and evidence

- The original dashboard password belongs to the built-in administrator. Removing a named account invalidates its sessions. The UI and WebSockets recheck sessions periodically. Media already delivered, in-flight downloads and already negotiated WebRTC connections cannot be recalled by deleting a session. Stop the service if immediate termination is essential.
- Treat all exported clips, CSVs and incident ZIPs as private. Downloaded copies are outside server retention and access controls. A ZIP contains available evidence and metadata, with no digital signature or chain-of-custody guarantee.
- Alert-triggered recording temporarily writes unselected footage to disk. Keep the host and its temporary directory private. Export and archive preparation use temporary files. Checks against indexed paths and file types assume a trusted local OS account.
- The audit trail is a bounded local record of login attempts, settings and account changes, acknowledgements and archive requests. It does not record every media read. Anyone with write access to the local database can change it.
- Verify notification recipients carefully. Pending jobs for a changed destination are cancelled. A request already sent may complete and transient retries can deliver duplicates.

The [architecture guide](docs/architecture.md) describes the network and storage boundaries. Review dependency updates, model sources and downloaded executables before deploying changes.
