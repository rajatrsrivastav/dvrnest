# DVRNest

**A local CCTV dashboard for Xiaomi Mi Home cameras and CP Plus or Dahua-style DVRs.** Watch live cameras, record selected sub-streams, review a day of footage and export incidents from your browser. Video analysis runs on a Mac or Linux computer you control.

[Architecture](docs/architecture.md) · [Operator guide](docs/operations.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md) · [License](LICENSE)

## Do I need a computer on-site?

For continuous monitoring, keep one computer awake and connected to the camera network. A small Linux PC on the same wired network is a practical permanent setup. A laptop works for testing. You can close the browser, but sleeping the host or taking it off the network interrupts analysis. The DVR keeps its own recording schedule independently.

You can view the dashboard remotely over a private network. See [deployment options](docs/architecture.md#where-to-run-it) before choosing hardware.

## What you get

- A multi-camera grid with WebRTC playback, MSE fallback and an HD single-camera view.
- Local object detection and temporary track numbers. No face recognition or identity matching.
- Editable zones, line crossings, occupancy, loitering, crowd, offline and tamper alerts.
- Optional continuous or alert-triggered local recording per camera, off by default. Each mode has its own storage budget.
- A playback timeline with camera and date selection, alert and sighting markers, seeking and speed controls.
- Downloadable snapshots, short clips, incident ZIPs, filtered alert CSVs and H.264 exports of up to 30 minutes.
- Administrator and viewer accounts, a local audit history and a Health page for storage, camera and detector status.
- Per-camera object filters, schedules and optional Telegram or HTTPS webhook delivery with retry status.

DVRNest never changes recorder settings or footage. Administrators can [test short read-only archive excerpts](docs/operations.md#check-dvr-archive-playback) on compatible DVRs. This cannot fill gaps in local analysis. Hardware support and clock alignment must be verified at the site. Object labels can be wrong. Review the evidence before acting on an alert.

## Quick start

Use macOS or Linux on ARM64 or x86-64 with Python 3.11+, [uv](https://docs.astral.sh/uv/), Git and FFmpeg including FFprobe and libx264. On macOS with Homebrew, run `brew install uv ffmpeg`. On Debian or Ubuntu, install `git` and `ffmpeg` through apt and install uv separately.

If using a DVR, the recorder must provide a live RTSP sub-stream using the Dahua-style channel path. A working mobile app alone does not establish compatibility.

```sh
git clone https://github.com/rajatrsrivastav/dvrnest.git
cd dvrnest
./setup.sh
./start.sh
```

Setup downloads Python packages, go2rtc and the default detector weights. The first launch can take longer while models load. Open [the local dashboard](http://127.0.0.1:8787/) on the same computer.

1. Create a dashboard password and choose **Xiaomi Mi Home**, **CP Plus / Dahua DVR** or **DVR and Xiaomi**. Enter credentials only in the local form.
2. For Xiaomi, follow the pairing steps below. For a DVR, enter its private IPv4 address, RTSP port and device login with live-view permission. Choose **Finish setup**. If the recorder rejects the login, verify it with the operator before trying again.
3. Check that camera timestamps advance and detection FPS becomes positive. Draw a test zone, choose **person**, save it and check the alert after an authorized walk-through.
4. Leave the terminal running or [enable the user service](docs/operations.md#autostart-and-moving-to-linux). Ctrl+C stops a foreground server.

Keep the dashboard on loopback. Never forward the dashboard, RTSP or relay ports to the public internet. Video stays on the host and connected viewers by default. Enabling external notifications can send snapshots outside your network.

## Xiaomi Cameras

Use the setup wizard or open **Settings → Xiaomi Cameras** as an administrator on the dashboard computer. A DVR is optional. Sign in with your Xiaomi account, choose the same region as Mi Home and complete any image, SMS or email challenge. Xiaomi cloud access is required for account discovery and connection setup. Keep the host on a network that can reach the camera directly.

Check the LAN IPv4 address for each discovered camera. Enter it manually if missing. For the Mi Home Security Camera 360° 1080p (MJSXJ05CM, `chuangmi.camera.ipc019`), start with **auto** and **tcp**. Select **Test stream**, then **Add camera**. Repeat for each camera. During setup, select **Finish setup** to retain the selection. A successful test confirms a video keyframe. Compatibility varies by firmware.

Use **Save camera** before testing changes to a running camera. If video times out, check the IP, power and region, then try UDP. An unsupported TUTK response indicates a firmware or provider compatibility issue. Removing a camera disables its stream and preserves history. **Disconnect account** also deletes the saved Xiaomi token and disables all cameras linked to that account. Changing sources briefly restarts live video and recording.

## Review a recording

In **Settings → Recording**, choose **Continuous** or **On alert** for a camera and save. Check **Health** for recording status and available disk space. Once a segment closes, open **Playback**, choose the camera and date, then select a recorded interval. **Alerts** and **Sightings** also provide time-specific playback links. See the [operator guide](docs/operations.md#record-and-review-video) for retention, formats and exports.

The upgrade has been exercised with generated video and temporary accounts. Real-device archive support, HD recovery, on-site rule tests, full-load performance and phone rendering still need validation. The two-reader relay and other TCP tests require a runner that permits loopback sockets.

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
