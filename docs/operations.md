# Operator guide

Run [setup](../README.md#quick-start) on the machine that will monitor your cameras. Keep the host awake and connected. The [architecture guide](architecture.md) covers hardware, data flow and network failures.

## Sign in and connect

- If you see **Sign in**, leave the username blank or use `admin` with the existing dashboard password. Named accounts use their own username and password. A software upgrade may require a fresh sign-in. An existing setup keeps its camera list and rules.
- On first launch, set a dashboard password of at least eight characters. Enter the recorder’s local IPv4 address, RTSP port (usually 554), device username and password. Your mobile app account may be different. Use a login with live-view permission only.
- Discovery reads sub-streams sequentially. It stops on the first rejection and pauses automatic retries. Check the device login with the operator before resubmitting. Never guess or provide credentials in chat. By default the scan considers up to 32 channels and stops after a run of unavailable channels. Set `CCTV_MAX_CHANNELS` from 1 to 64 to bound the scan.
- After a DVR rejection, sign in as a dashboard administrator or refresh the page. **Reconnect your DVR** asks for the device username and password. Confirm both with the recorder owner and check live-view permissions before submitting. Recovery checks only the enabled channels on the same configured recorder. A rejection stops the check immediately. Choose **Continue without live video** to review stored footage. The banner offers **Enter DVR login** when you are ready.
- In **Settings → DVR connection**, a normal rescan can reuse the saved login for the same recorder when both login fields are blank and there has been no rejection. To replace just the password, leave the username blank. Enter both for a new host, port or username. A scan pauses live video and recording. A failed network check preserves the previous login and recording choices. Restore connectivity before rescanning. Successfully changing the host or port switches local recording off for all channels. Review camera mappings, recording choices, rules and notification destinations before relying on the new installation. History stays associated with the existing channel IDs.
- If you see a Keychain prompt, check that the request comes from the local Python installation running this dashboard. A local failure to read the saved login occurs before a connection attempt. Once on the DVR network, retry with both login fields blank to allow access to the saved login. Only enter a replacement through the local form if needed.

## Choose account access

In **Settings → Accounts**, create a named account. Choose **Viewer** for people who need live video, rules, health, alerts, sightings, local playback and downloads. This includes every camera. Only administrators can change configuration, arm the system, acknowledge alerts, manage users or use the DVR archive. The original administrator and your own account cannot be removed. Removing a named user signs their sessions out. Review the latest 200 audit entries under **Recent activity**.

## Adjust detection for each camera

Open **Settings → Detection filters**, expand a camera and check the object types to ignore. For an indoor stockroom, consider ignoring trucks and buses. Leave vehicles available at the gate. Save settings and check the ignored count after reopening Settings. Uncheck an object to restore it. Filtering happens after inference and before tracking. It affects new sightings, on-screen boxes, counts and rules. Historical rows remain until retention removes them. To silence only one alert, change the object's selection in that rule instead.

## Daily use

1. In **Live**, select a camera for HD. The grid uses the sub-stream, shared with detection. HD can open one additional main stream while selected. The player attempts WebRTC locally and falls back to Media Source Extensions (MSE), then SD when needed. Offscreen grid players can pause. The detector continues independently.
2. Draw at least three corners for a zone or two endpoints for a crossing line. Drag points to adjust, choose object types and set active hours, dwell and cooldown in seconds. Save and edit rules from the same panel. Loitering and crowd thresholds apply to people. A cooldown applies across track IDs for that rule and alert kind.
3. Use **Settings → Alert schedule** to set multiple windows. Days refer to the start of a window in the host computer’s local time, including overnight shifts. A manual arm/disarm override lasts until you reselect the schedule. Disarming suppresses alerts. Sightings and crossing counts continue.
4. **Sightings** filters by camera, object, time or track number. Open a thumbnail to inspect it. **Alerts** shows snapshots, clips and acknowledgement. Clips target five seconds before and after the event. Wait for post-event footage and encoding. Startup, signal loss, heavy load and shutdown can shorten or prevent clips. **Health** shows recent activity, daily totals, detection FPS, last frame, recording state and disk space.
5. Verify a new zone using an authorized walk-through. Check the overlay, sighting, annotated alert, playable clip and acknowledgement. Remove the temporary rule. Test SD and HD separately and check the count of online cameras after a restart.

The dashboard reports detection rate separately from playback. Start with Balanced on an 8 GB Mac. Maximum requests more frames with a larger model. VideoToolbox and Core ML are preferred on Apple Silicon. Native inference runs in a separate process. If detection fails, check setup and restart after correcting the model installation. Performance depends on codec, resolution and camera count.

## Record and review video

In **Settings → Recording**, choose a mode per camera, check the storage limits and save. DVRNest records video without audio from the shared sub-stream. It leaves the DVR's own recording schedule untouched. The browser can be closed while the host stays awake.

| Mode | What is saved | Default budget across all cameras |
| --- | --- | --- |
| Off | No local recording segments. Alert snapshots and short clips still work. | Default for every camera |
| Continuous | All completed segments, typically about one minute each, even when disarmed | 7 days or 10 GiB |
| On alert | Temporary video on disk in roughly ten-second segments. An alert keeps complete segments overlapping 15 seconds before and 30 seconds after it. | 14 days or 5 GiB including the buffer |

Adjust the alert window from 0–300 seconds before and 0–600 seconds after. Disarming suppresses new rule alerts while the temporary buffer continues. A late start or outage may shorten coverage. Segment boundaries depend on camera keyframes. A forced shutdown can lose an unfinished segment. Switching to Off stops recording and leaves previously saved footage subject to retention.

The first age or size limit reached removes the oldest footage in that mode. Limits apply periodically and can be exceeded while files are open. Recording pauses at the free-space threshold (2 GiB by default) and resumes when space recovers. Check **Health** before increasing the budget. Its recording totals include closed buffer segments and exclude files still being written. Eight streams averaging 0.5 Mbit/s each consume about 40 GiB per day, so a shared 10 GiB budget would hold about six hours.

1. Open **Playback**, choose a camera and date in the browser's time zone, and select a colored range, a listed recording or an event marker. **Jump to** accepts a time down to the second. Use the video controls to pause or seek within the file and **Speed** to change the rate.
2. Refresh after a segment closes. Playback advances through contiguous segments and stops at gaps. Markers can exist without local video. A missing interval can reflect retention, signal loss or recording being off.
3. In **Alerts**, filter by camera, object, kind, dates or a rule name in Search. **Sightings** supports camera, date, object and track search. **Playback** on a result opens that point in time. The newest 500 alerts or 200 sightings are shown. Narrow the dates for older results.
4. Use **Export local recording** for up to 30 continuous minutes. Exports convert to H.264 MP4 and require free temporary space. Native playback of HEVC depends on the browser. Try a shorter export if encoding takes too long. The server rejects a range across a gap.
5. **Save image**, **Save clip** and **Incident ZIP** download the available evidence. The ZIP includes alert details and whichever snapshot and clip are still present. Wait for the post-event clip before downloading. The CSV link exports up to 10,000 matching alerts in UTC. Keep downloads private.

## Check DVR archive playback

This optional read-only feature needs an existing login authorized for playback. Support depends on recorder firmware and has not been confirmed on a physical recorder. It never lists the entire archive or changes DVR settings.

1. As administrator, choose a camera under **Playback → DVR archive**. Pick a short interval in the past with known footage. Enter the start in the browser's local time. Set **Recorder zone** to the recorder clock's IANA time zone if necessary. The default is UTC. Split requests across daylight-saving changes.
2. Select **Check archive support**. A successful frame enables **Play archive**. Verify the timestamp against the DVR. The probe is cached until a successful rescan. No playback at the test time can also mean missing footage or an incorrect clock. If unsupported, the control is hidden and a message explains why.
3. Only one request runs at a time. Each excerpt is limited to 120 seconds and 128 MiB. Preparation can take about as long as the requested interval. If the device rejects a login, live and archive attempts stop. Confirm the device login with the operator before any further attempt.

## Data, notifications and private access

The default folders are `~/Library/Application Support/LocalCCTV` on macOS and `~/.local/share/local-cctv` on Linux. They contain SQLite history, recordings, snapshots, clips, models and sensitive local state. Restrict access to your user. Use a private directory for any `CCTV_DATA` override. The default Mac installation uses Keychain when available. Linux, custom directories and fallback storage use encrypted files with a key on the same machine. A person able to read the key and files can recover the secrets. Keep backups private. Legacy generated go2rtc configuration is retired during migration.

Alert and sighting history defaults to seven days with a separate 10 GiB snapshot and clip budget. Cleanup checks every five minutes and removes oldest media first under disk pressure. Database entries can outlive their images. Models, database and other files are outside the media limit.

Telegram and webhook delivery are off by default. Enabling them sends alert details and available snapshots to the configured destination. Webhooks use HTTPS and send multipart fields `title`, `detail`, `snapshot` when an image exists, otherwise JSON. Leave saved secrets blank to retain them.

**Alerts** shows each destination's status and attempt count. A timeout, transport error, HTTP 408, 429 or server error can cause retries after 2 and 8 seconds. A successful destination is not retried because another one failed. A full queue marks a delivery dropped. Changing its recipient cancels a pending retry. A restart marks unfinished attempts interrupted and does not replay them. Check the local alert even if a notification never arrives.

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
