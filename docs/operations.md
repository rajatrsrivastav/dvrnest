# Operator guide

Run [setup](../README.md#quick-start) on the machine that will monitor your cameras. Keep the host awake and connected. The [architecture guide](architecture.md) covers hardware, data flow and network failures.

## Sign in and connect

- If you see **Sign in**, enter the existing dashboard password. A software upgrade may require a fresh sign-in. An existing setup keeps its camera list and rules.
- On first launch, set a dashboard password of at least eight characters. Enter the recorder’s local IPv4 address, RTSP port (usually 554), device username and password. Your mobile app account may be different. Use a login with live-view permission only.
- Discovery reads sub-streams sequentially. It stops on the first rejection and pauses automatic retries. Check the device login with the operator before resubmitting. Never guess or provide credentials in chat. By default the scan considers up to 32 channels and stops after a run of unavailable channels. Set `CCTV_MAX_CHANNELS` from 1 to 64 to bound the scan.
- In **Settings → DVR connection**, leave both fields blank to reuse the saved login for the same recorder. To replace just the password, leave the username blank. Enter both for a new host, port or username. A scan pauses live video. After a failed scan, correct the problem before rescanning.
- If you see a Keychain prompt, check that the request comes from the local Python installation running this dashboard. An unavailable password can be entered in Settings.

## Adjust detection for each camera

Open **Settings → Detection filters**, expand a camera and check the object types to ignore. For an indoor stockroom, consider ignoring trucks and buses. Leave vehicles available at the gate. Save settings and check the ignored count after reopening Settings. Uncheck an object to restore it. Filtering happens after inference and before tracking. It affects new sightings, on-screen boxes, counts and rules. Historical rows remain until retention removes them. To silence only one alert, change the object's selection in that rule instead.

## Daily use

1. In **Live**, select a camera for HD. The grid uses the sub-stream, shared with detection. HD can open one additional main stream while selected. The player attempts WebRTC locally and falls back to Media Source Extensions (MSE), then SD when needed. Offscreen grid players can pause. The detector continues independently.
2. Draw at least three corners for a zone or two endpoints for a crossing line. Drag points to adjust, choose object types and set active hours, dwell and cooldown in seconds. Save and edit rules from the same panel. Loitering and crowd thresholds apply to people. A cooldown applies across track IDs for that rule and alert kind.
3. Use **Settings → Alert schedule** to set multiple windows. Days refer to the start of a window in the host computer’s local time, including overnight shifts. A manual arm/disarm override lasts until you reselect the schedule. Disarming suppresses alerts. Sightings and crossing counts continue.
4. **Sightings** filters by camera, object, time or track number. Open a thumbnail to inspect it. **Alerts** shows snapshots, clips and acknowledgement. Clips target five seconds before and after the event. Wait for post-event footage and encoding. Startup, signal loss, heavy load and shutdown can shorten or prevent clips. **Timeline** shows recent activity and daily totals.
5. Verify a new zone using an authorized walk-through. Check the overlay, sighting, annotated alert, playable clip and acknowledgement. Remove the temporary rule. Test SD and HD separately and check the count of online cameras after a restart.

The dashboard reports detection rate separately from playback. Start with Balanced on an 8 GB Mac. Maximum requests more frames with a larger model. VideoToolbox and Core ML are preferred on Apple Silicon. Native inference runs in a separate process. If detection fails, check setup and restart after correcting the model installation. Performance depends on codec, resolution and camera count.

## Data, notifications and private access

The default folders are `~/Library/Application Support/LocalCCTV` on macOS and `~/.local/share/local-cctv` on Linux. They contain SQLite history, snapshots, clips, models and sensitive local state. Restrict access to your user. Use a private directory for any `CCTV_DATA` override. The default Mac installation uses Keychain when available. Linux, custom directories and fallback storage use encrypted files with a key on the same machine. A person able to read the key and files can recover the secrets. Keep backups private. Legacy generated go2rtc configuration is retired during migration.

Retention defaults to seven days and a 10 GiB media budget. Cleanup checks every five minutes and removes oldest media first under disk pressure. Database entries can outlive their images. Models, database and other files are outside the media limit.

Telegram and webhook delivery are off by default. Enabling them sends alert details and available snapshots to the configured destination. Webhooks use HTTPS and send multipart fields `title`, `detail`, `snapshot` when an image exists, otherwise JSON. Leave saved secrets blank to retain them.

Only loopback addresses are accepted. Do not forward camera, relay or dashboard ports to the Internet. For optional private HTTPS, finish setup locally, configure [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) and restrict access to trusted tailnet members. Set `CCTV_TAILSCALE_HOST` to the exact machine hostname ending in `.ts.net` before starting the dashboard. Serve the root of that hostname with `tailscale serve --bg http://127.0.0.1:8787`. Review `tailscale serve status`. Remote viewers use MSE. Do not enable Funnel.

## Autostart and moving to Linux

Stop the manual server first. Run these commands from the checkout as the account that will own the service. Review the definition before installing it.

```sh
.venv/bin/python -m cctv service show
.venv/bin/python -m cctv service install
# When you want to disable autostart
.venv/bin/python -m cctv service remove
```

The installer uses a launchd user agent on macOS and a systemd user service on Linux. Each starts at login and restarts on failure. For a headless Linux host, arrange for the user service manager to run at boot. Check with `systemctl --user status local-cctv` or `launchctl print gui/$(id -u)/local.local-cctv.dashboard`. Remove the service before moving its checkout. Sleep or logout may interrupt monitoring.

For a mini PC, transfer the source and lockfile. Run setup on the target machine with uv and FFmpeg installed. Do not transfer the Mac virtual environment, vendor binaries or Keychain. Stop the old readers first and configure the new installation from its local browser. Use a fresh installation unless a separate data migration is planned. Existing media paths are absolute and secrets are machine-local.


## Troubleshooting

| Symptom | Next check |
| --- | --- |
| The page opens but every camera is offline | Verify the host can reach the recorder's private network and that the recorder has power. Compare the time of the last frames. A laptop that changed networks may still serve the dashboard. |
| One channel is down | Check that channel in the recorder's own viewer, then verify that its sub-stream is available to the live-view account. |
| The recorder rejected a login | Stop. Confirm the device credentials and permissions with the operator. Correct them once in Settings. |
| The grid works but HD falls back | Check main-stream availability, concurrent stream limits, codec and host load. HD requires a separate main stream. |
| Video plays with no boxes | Check the model status, detection FPS and ignored classes. Wait for warm-up. Review the [detection checklist](architecture.md#investigate-a-wrong-label). |
| A clip is missing | Check whether the camera had frames at the event, allow time to encode, check the disk budget and verify FFmpeg includes libx264. |
| Changes to the page seem stale | Refresh the tab. For development run `./start.sh --reload --no-browser`. Python changes briefly restart camera workers. |
| An old checkout still owns the port | Stop its service or terminal first. On macOS `Restart.command` recognizes a legacy CLI started from the same checkout and otherwise refuses to stop an unknown listener. |

When upgrading, stop the service, back up the private data directory while offline, update the checkout and rerun `./setup.sh`. Restart and verify live video, model status and a local test alert. Keep the previous source revision and matching data backup together for rollback. A database migration may make an older binary unsuitable for the new data. Avoid running two installations against the same recorder.
