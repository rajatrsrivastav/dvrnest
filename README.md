# DVRNest

**A local CCTV dashboard for CP Plus and Dahua-style DVRs.** Watch live cameras in a browser, search object sightings and receive alerts when someone enters a zone or crosses a line. Video analysis runs on a Mac or Linux computer you control.

[Architecture](docs/architecture.md) · [Operator guide](docs/operations.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [License](LICENSE)

## Do I need a computer on-site?

For continuous monitoring, keep one computer awake and connected to the DVR. A small Linux PC on the same wired network is a practical permanent setup. A laptop works for testing. You can close the browser, but sleeping the host or taking it off the network interrupts analysis. The DVR keeps its own recording schedule independently.

You can view the dashboard remotely over a private network. See [deployment options](docs/architecture.md#where-to-run-it) before choosing hardware.

## What you get

- A multi-camera grid with WebRTC playback, MSE fallback and an HD single-camera view.
- Local object detection and temporary track numbers. No face recognition or identity matching.
- Editable zones, line crossings, occupancy, loitering, crowd, offline and tamper alerts.
- Searchable sightings, snapshots, short event clips, acknowledgement and a daily timeline.
- Per-camera object filters, schedules, storage limits and optional Telegram or HTTPS webhook delivery.

DVRNest reads live video only. It cannot configure your recorder, replay its archive or recover events from periods when the monitoring host was down. Object labels can be wrong. Review the evidence before acting on an alert.

## Quick start

Use macOS or Linux on ARM64 or x86-64 with Python 3.11+, [uv](https://docs.astral.sh/uv/), Git and FFmpeg including FFprobe and libx264. On macOS with Homebrew, run `brew install uv ffmpeg`. On Debian or Ubuntu, install `git` and `ffmpeg` through apt and install uv separately.

The recorder must provide a live RTSP sub-stream using the Dahua-style channel path. A working mobile app alone does not establish compatibility.

```sh
git clone https://github.com/rajatrsrivastav/dvrnest.git
cd dvrnest
./setup.sh
./start.sh
```

Setup downloads Python packages, go2rtc and the default detector weights. The first launch can take longer while models load. Open [the local dashboard](http://127.0.0.1:8787/) on the same computer.

1. Create a dashboard password. Enter the recorder's private IPv4 address, RTSP port and a device login with live-view permission. Enter credentials only in the local form.
2. Start discovery. If the recorder rejects the login, verify it with the operator before trying again.
3. Check that camera timestamps advance and detection FPS becomes positive. Draw a test zone, choose **person**, save it and check the alert after an authorized walk-through.
4. Leave the terminal running or [enable the user service](docs/operations.md#autostart-and-moving-to-linux). Ctrl+C stops a foreground server.

Keep the dashboard on loopback. Never forward the dashboard, RTSP or relay ports to the public internet. Video stays on the host and connected viewers by default. Enabling external notifications can send snapshots outside your network.

## Project layout

| Path | Purpose |
| --- | --- |
| [src/cctv](src/cctv/) | Python service, DVR input, relay, detector, rules and storage |
| [src/cctv/web](src/cctv/web/) | Browser interface, video player and overlay rendering |
| [tests](tests/) | Simulated DVR, synthetic video and application tests |
| [docs](docs/) | Architecture, installation choices and daily operation |

Run `.venv/bin/python -m pytest -q -rs` after setup. See [Contributing](CONTRIBUTING.md) for working without a recorder or downloading model weights.

## License

DVRNest is released under the [GNU Affero General Public License v3.0 only](LICENSE). The installer retrieves [Ultralytics YOLO](https://www.ultralytics.com/license) models and [go2rtc](https://github.com/AlexxIT/go2rtc) separately. Review their terms and those of your [FFmpeg build](https://ffmpeg.org/legal.html) before distributing a package. If you run a modified version for remote users, make the corresponding source available to them as described in section 13 of the license.
