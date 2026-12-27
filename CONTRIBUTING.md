# Contributing to DVRNest

Start with the [architecture guide](docs/architecture.md) and search existing issues before opening a new one. Keep reports reproducible with synthetic footage. Never attach real camera images, addresses, account details, raw logs or databases. Use the [security policy](SECURITY.md) for sensitive reports.

## Development

Use Python 3.11 or newer, uv, FFmpeg with FFprobe and libx264, and Node.js for browser logic tests. This path needs no recorder credentials or model weights.

```sh
uv sync --frozen --extra dev
.venv/bin/python -c 'from cctv.setup_cmd import install_go2rtc; install_go2rtc()'
.venv/bin/python -m pytest -q -rs
```

The relay download is optional for unit tests. Check skipped tests before claiming integration coverage. For full local testing use a machine that permits loopback TCP. The suite creates temporary data, uses a simulated Digest recorder and generates test frames. Keep live cameras outside CI.

For UI development, complete normal setup and run `./start.sh --reload --no-browser` on an authorized test host. Python edits restart monitoring. Refresh the page for static assets. Use a separate private `CCTV_DATA` directory for experiments.

## Pull requests

- Keep DVR operations read-only. Stop at the first authentication rejection. Preserve loopback defaults and the local setup boundary.
- Include a regression test for changed behavior. For playback changes, check grid, HD fallback, repeated navigation and cleanup. Use synthetic examples in screenshots.
- Describe the user-visible change, test commands, skipped checks and any migration or rollback steps. Update the appropriate guide.
- Review the staged diff for credentials, local paths and footage. Submit only work you have the right to contribute under the [project license](LICENSE).
