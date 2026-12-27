# Security policy

## Reporting a vulnerability

Use **Security → Report a vulnerability** on the [GitHub repository](https://github.com/rajatrsrivastav/dvrnest/security) if private reporting is available. Otherwise open a public issue asking the maintainer for a private contact channel. Leave out the vulnerability details until a private channel is available.

Include the affected revision, platform, observed behavior, impact and a minimal reproduction using synthetic data. Omit live addresses, credentials, cookies, tokens, footage, databases and unfiltered logs. Do not test against anyone else's recorder.

## Deployment boundaries

- Run the server under a dedicated, unprivileged account on a trusted machine. Keep the recorder on a private network and use a live-view-only device account.
- Use the built-in loopback binding. Finish initial setup locally. Restrict any private remote access to intended operators. A signed-in operator can change settings and view stored media.
- Keep the data directory, Keychain and backups private. The fallback encryption key lives alongside local state. A user with access to both can recover secrets.
- Review notification destinations before enabling them. Disabling a destination does not recall previously delivered snapshots.
- If a secret leaks, stop the service, revoke or rotate the affected secret through its provider and confirm the replacement before restarting. Never retry rejected DVR credentials automatically.

The [architecture guide](docs/architecture.md) describes the network and storage boundaries. Review dependency updates, model sources and downloaded executables before deploying changes.
