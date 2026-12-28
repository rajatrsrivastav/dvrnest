# How DVRNest works

[Overview](../README.md) · [Operator guide](operations.md) · [Security policy](../SECURITY.md)

## Where to run it

**For a site you want to monitor all day, leave one computer running on the recorder's network.** A small wired Linux host can serve every camera on a single recorder. It can sit in a cabinet without a screen after setup. You can close the browser and take your personal laptop away. The monitoring computer must stay awake, powered and able to reach the recorder.

The DVR receives video and handles its own recording according to its existing configuration. DVRNest is a separate application. It reads live video, runs object detection and stores selected evidence. It installs nothing on the recorder. An administrator can explicitly request short archive excerpts when supported. DVRNest does not run retrospective analysis or reconstruct missed alerts.

| Arrangement | What stays at the site | What happens when you leave |
| --- | --- | --- |
| Testing on a laptop | DVR and cameras | Monitoring stops if that laptop sleeps or loses its route to the DVR. Previously saved evidence travels with the laptop. |
| Always-on host on the LAN | DVR, cameras and one Mac, Linux PC or compatible existing server | Local analysis continues without viewers. Remote access is optional. This is the simplest continuous setup. |
| Off-site host over a private routed network | DVR, cameras and a router or gateway able to provide the private route | An always-on computer elsewhere processes the streams. Every analyzed feed crosses the uplink. A WAN or tunnel failure interrupts analysis. |
| DVR alone | DVR and cameras | The recorder can keep recording independently. No DVRNest sightings, rules, clips or notifications run. |

A static website or short-lived function cannot run this service. A remote VM would need a persistent disk, native media tools, enough inference capacity and private connectivity to the site. The app manages one optional recorder and independently paired Xiaomi cameras per installation. Changing the recorder address is a replacement operation. Review channel names, rules and filters after any remapping.

### Xiaomi inputs

Each enabled Xiaomi device has one named go2rtc stream, shared by the detector, local recorder and browser viewers. The same stream offers an H.264 transcode for clients that cannot decode HEVC. Quality and transport are set per device. The database assigns stable channels starting at 1000000 and uses the same camera IDs for zones, rules and evidence as DVR channels. DVR discovery never changes these rows. Recorder archive requests only accept DVR cameras.

Pairing uses an isolated go2rtc 1.11 process with authenticated loopback HTTP. The setup session expires after 30 minutes and a verification challenge after five. The first config path is a private FIFO that captures the provider's token update in memory. Relay configuration arrives on stdin. The host saves paired tokens in Keychain on a default Mac installation or the encrypted secret backend for Linux and custom data directories. Account IDs, regions and device connection metadata are stored in SQLite. Passwords and verification codes are transient.

### Recommended layout

```mermaid
flowchart TD
    C[Cameras] --> D[DVR]
    D --> A[Recorder archive]
    A -->|Optional short playback| H
    D -->|Live RTSP over LAN| H[DVRNest host]
    X[Xiaomi cameras] -->|LAN video| H
    H -->|Account and connection setup| M[Xiaomi cloud]
    H --> S[Local history and clips]
    H --> B[Local browser]
    H -->|Optional| P[Private HTTPS proxy]
    P --> R[Remote operator]
    H -->|Opt in| N[Notification service]
```

On the LAN, the host opens an outbound connection to the DVR's RTSP port, normally TCP 554. The dashboard listens on loopback port 8787. Opening [localhost](http://127.0.0.1:8787/) on a phone points at the phone itself. A dashboard that loads on a laptop only proves the laptop can reach its own web server.

**Remote viewing** and **remote processing** have different network requirements.

- For remote viewing, run DVRNest at the site. Complete local setup first. [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) can proxy the loopback web service to authorized tailnet devices over HTTPS. Set the exact host as described in the [operator guide](operations.md#data-notifications-and-private-access). Keep Funnel off. Remote players use MSE.
- For remote processing, the off-site host needs a private route to the recorder's LAN address. A site-to-site VPN or a [subnet router](https://tailscale.com/docs/features/subnet-routers) at the site can supply it. Serve alone publishes no route to the DVR. Restrict access to the intended host and recorder. Check for overlapping LAN address ranges.
- Do not open inbound public ports for the DVR, the relay or the dashboard. Public access to this project's source code gives nobody access to a deployed system.

### Failures and recovery

| Failure | What still works | What to check |
| --- | --- | --- |
| Browser closes | Capture, tracking, rules, notifications and retention | Reopen the dashboard. Offscreen players can pause by design. |
| Internet fails, LAN stays up | Local viewing and analysis with dependencies installed | External notifications and remote viewing may be unavailable. Do not assume missed notifications will be replayed. |
| All cameras go offline together | Local UI and stored history if the host stays up | Compare last frame times. Check recorder power, Ethernet, Wi-Fi changes, the private route and network policy before touching credentials. |
| Detector fails to load | Live video may still work | Check model status, weight files and the selected profile. A working video player does not guarantee working detection. |
| Host sleeps or loses power | Independent DVR functions | No monitoring during downtime. The host cannot report its own outage. Use separate availability monitoring when needed. |
| Recorder rejects authentication | Stored evidence and settings | Automatic retries pause. Confirm a live-view login with the owner before submitting a correction. |

## From recorder to browser

```mermaid
flowchart TD
    D[DVR] -->|SD per enabled camera| F[FFmpeg stream copy]
    D -->|HD on demand| M[Main stream copy]
    F --> G[go2rtc]
    M --> G
    G -->|WebRTC or MSE| V[Browser video]
    G -->|Local SD restream| X[FFmpeg decoder]
    G -->|Optional SD stream copy| R[MP4 segments]
    R --> S
    X --> B[JPEG ring]
    X --> Q[Latest frames]
    Q --> Y[Detector worker]
    Y --> T[Tracker and rules]
    T -->|WebSocket| O[Browser overlays]
    T --> E[Event writer]
    B --> E
    E --> S[SQLite and media]
```

1. **Start.** The CLI reserves the local listener before opening camera readers. FastAPI owns application lifetime. A data-directory lock prevents duplicate workers using the same state. Use one server process per installation.
2. **Discover.** Local setup validates an explicit private IPv4 address and device login. FFprobe reads the Dahua-style path `/cam/realmonitor?channel=N&subtype=1` over RTSP/TCP. It checks channels sequentially, normally up to 32, with early exit for unavailable channels. A sparse recorder may have later channels beyond a gap. A rejection stops discovery.
3. **Share.** The source service serializes login attempts. FFmpeg receives input manifests on stdin and stream-copies video into an authenticated local MPEG-TS source for go2rtc. Each active camera profile has a shared upstream. Eight grid cameras normally require eight sub-streams. Selecting one HD feed can add a ninth connection for subtype 0. Additional viewers still consume host resources and outgoing bandwidth.
4. **Play.** The browser negotiates WebRTC through the authenticated dashboard. MSE receives fragmented video over a WebSocket when needed. The relay can request H.264 transcoding for an incompatible source. A stalled player reconnects and an unavailable main stream can fall back to SD. HD viewing leaves analysis on the sub-stream.
5. **Analyze.** A separate local FFmpeg reader decodes each enabled sub-stream. On macOS the reader prefers VideoToolbox and can fall back to software decoding. Frames are size-bounded and passed to Python as pixels. A sampled frame feeds both the evidence buffer and the latest-frame queue.
6. **Overlay.** The UI draws normalized boxes from the metadata socket over video. Video and inference travel independently. Network buffering can make boxes lag moving objects. If HD and SD use different crops, their boxes can appear misaligned.

### Internal interfaces

| Interface | Role |
| --- | --- |
| `/api/bootstrap`, `/api/setup`, `/api/login` | Determine initial state, perform local-only setup and start a dashboard session |
| `/api/status`, `/api/cameras`, `/api/ws` | Report camera health, detector throughput, tracks and live updates |
| `/api/webrtc/{channel}`, `/api/mse/{channel}` | Negotiate local WebRTC or stream MSE media. HD requests use the main profile. |
| `/api/setup/session`, `/api/xiaomi/*` | Pair, discover and test locally during setup or as a local administrator. Saved camera changes require an administrator session. |
| `/api/settings`, `/api/arm`, `/api/dvr` | Update operator settings, arming and recorder connection |
| `/api/zones`, `/api/lines` | Save rule geometry and thresholds |
| `/api/sightings`, `/api/alerts`, `/api/media/{kind}/{record_id}` | Search stored records and retrieve their authorized media |
| `/api/playback`, `/api/export` | Retrieve local ranges and event markers or encode a contiguous H.264 excerpt |
| `/api/alerts.csv`, `/api/incident/{alert_id}` | Export filtered alerts or one incident with available evidence |
| `/api/archive/probe`, `/api/archive/play` | Administrator-only, user-initiated recorder reads |
| `/api/users`, `/api/audit` | Administrator-only account management and recent activity |

A recorder **channel** selects a stream. A database **camera ID** identifies local rules, filters and history. A **track ID** describes one object's track on a camera for a limited time. Keep those identifiers separate when debugging.

## Detection and tracking

| Profile | Model | Target per camera | General score floor | Model input |
| --- | --- | --- | --- | --- |
| Balanced | YOLO11n | 5 FPS | 0.35 | 640 px |
| Maximum | YOLO11s | 12 FPS | 0.30 | 640 px |

The default detector keeps person, bicycle, car, motorcycle, bus, truck, bird, cat, dog, horse, sheep and cow. Animal predictions require 0.55. Scores are model estimates. A high score can still describe the wrong object. Maximum uses a larger model and lower general floor, so it can introduce additional false detections. Selecting it does not increase the DVR's source resolution.

The engine keeps one pending frame per camera, replacing it in place when a newer one arrives. Up to four cameras share an inference batch. Under load the system drops intermediate frames to keep results current. Model warm-up runs away from the web request path. An isolated process uses shared memory for inference. Apple Silicon prefers Core ML with CPU and Neural Engine enabled. The PyTorch path checks MPS or CUDA where available, then CPU. The standard Linux dependency selection installs CPU builds.

### When a box becomes a sighting

1. The engine drops excluded camera classes before tracking. This saves downstream work but the detector still processes the image.
2. Each camera has a tracker. A prediction of at least 0.45 can start a track. The tracker first assigns strong matches, then permits weaker same-class matches to continue an existing track. It compares overlap with a motion prediction and a stationary alternative. The default overlap threshold is 0.30.
3. Ordinary tracks require two observations. Trucks require three or more consecutive observations at or above 0.45 spanning at least one second. A miss or weak observation resets the truck confirmation window. Once confirmed, a truck can use normal weak matches. A very fast or partially hidden truck may therefore be missed.
4. A confirmed visible track gets a snapshot, a sighting and an overlay. The start time comes from its first observation. The image reflects confirmation time. Losing a track for more than 12 missed updates or more than three seconds expires it. A new track can receive a new number even if the same physical object reappears.
5. Tracking is per camera. IDs come from reserved database ranges and can skip numbers. They cannot identify a person across cameras or visits. A daily total measures tracks, so a parked bicycle that repeatedly disappears from view can produce several sightings.

### Investigate a wrong label

For example, stacked materials in a dim indoor scene may briefly resemble a truck. First check which part of the pipeline is producing the unwanted result.

| What you observe | Action | Trade-off |
| --- | --- | --- |
| A wrong object in Sightings | Open its thumbnail and check the box, camera, duration and time. Compare the same scene in daylight and at night. | A snapshot shows one sampled moment. It cannot prove every prediction in the track was wrong. |
| Vehicles can never appear in that room | Under **Settings → Detection filters**, expand that camera, check **truck** and save. Keep it unchecked outdoors. | Excludes all future trucks there, including genuine ones, until restored. Existing history remains. |
| A vehicle is valid but should never trigger an entry alarm | Edit the zone's object list to include only the desired types. Draw a tight polygon around the entry. | Sightings outside the rule still appear. |
| A passing object triggers repeated alerts | Increase minimum dwell for that zone or adjust the rule cooldown. | Higher dwell can miss short visits. Cooldown can suppress a second real event. |
| The same object gets many IDs | Check occlusion, frame rate, glare and unstable input. Compare clip timing with the dashboard's per-camera FPS. | More compute cannot recover detail missing from the sub-stream. |
| The box appears displaced only in HD | Compare SD and HD field of view and delay. | Detection always uses SD. A larger display can amplify alignment errors. |

**Validate one change at a time.** Choose a camera and fixed observation interval. Record the number of genuine events, missed events, false alerts and duplicate tracks using locally reviewed evidence. Repeat at comparable times after the change. Precision is correct detections divided by all detections. Recall is genuine events detected divided by all genuine events, including those missed. A silent camera may simply be over-filtered. Never upload identifiable footage to a public issue.

## Rules and evidence

**Zones.** Coordinates are normalized to the video area. Either the bottom center or center of a selected object's box inside the polygon counts as inside. Minimum dwell delays the first zone alert. Loitering and crowd thresholds apply to people. A short occlusion may preserve dwell while the tracker retains the ID. Invisible tracks do not add to occupancy.

**Lines.** A crossing needs a change of side across the finite segment using the bottom center of the box. Touching the line alone does not count. Reversing endpoints swaps the direction labels. Test one crossing each way. Crossings can increment totals while disarmed.

**Scheduling.** A manual override stays active until the operator returns to schedule mode. Schedules use the server's local clock. A Monday 22:00–06:00 window includes early Tuesday. Rule-specific hours further restrict alerts. Cooldown is shared across track IDs for the same camera, rule and alert kind. Disarming suppresses alerts while sightings continue.

**Health.** Offline detection uses a 12-second missing-frame threshold and a 20-second startup grace period. Periodic checks and warm-up can add delay. Tamper detection compares brightness, contrast and sharpness against a moving baseline. A sustained abnormal image for roughly four seconds can trigger it. Lighting changes can resemble obstruction. Offline evidence may show the last good frame.

**Event media.** Each camera retains a rolling buffer of JPEGs capped at about 15 seconds or 8 MiB, whichever limit is reached first. Alerts with a frame can immediately save a snapshot. A background writer collects about five seconds on either side of the event and encodes H.264 MP4. It has a bounded queue. Startup, missing frames, concurrent events and disk pressure can shorten or prevent a clip. These clips are independent of the recording mode.

**Recording.** Each opted-in camera has a supervised FFmpeg reader of the shared local SD stream. The recorder copies the video without decoding it. Continuous mode targets 60-second MP4s. Event mode targets ten-second MP4s. Existing keyframes determine actual boundaries. The writer anchors the first segment to the host file completion time minus its duration and aligns subsequent segments within two seconds of the previous end. Host clock changes and stream interruptions can create gaps or overlaps. This timeline is approximate.

FFmpeg writes to a private incoming directory. Only closed files with complete MP4 boxes enter the SQLite index. The writer checks pending alert windows when publishing. An alert also marks previously buffered overlapping segments visible. Hidden pre-roll cannot be fetched by ID. Startup discards unfinished and orphaned managed files and removes stale index entries. There is a small crash window between rename and transaction commit.

**Playback and exports.** The browser requests a local calendar day, including shorter or longer daylight-saving days. The API accepts at most 26 hours. It returns segment IDs, times, sizes and modes alongside alert and sighting markers. The authenticated media route supports byte ranges. One local range encoder at a time decodes from the preceding segment boundary and trims to the requested interval. This costs more CPU than stream copy but avoids including the earlier keyframe in the download. Incident exports use fixed ZIP entry names and omit storage paths.

**Recorder archive.** A separate user action requests a bounded RTSP playback path for the selected channel and recorder-local times. A probe must decode a frame before playback is enabled. One archive session is admitted at a time. It shares the live login lock and rejection state. An unavailable network leaves capability unknown. A successful rescan clears the cached result. A temporary video-only H.264 file is removed after the response. Playback depends on firmware, permissions and clock agreement. No recorder-side search, configuration or deletion API is used.

**Delivery.** Notifications run independently through a bounded queue of 32 jobs. Telegram and HTTPS webhooks are opt-in and can carry image data. Each target has its own delivery status and at most three attempts. A monotonic priority queue allows other jobs to run during backoff. The database keeps outcomes with their alert. Recipient changes invalidate queued jobs for that target. Check the local Alerts page first.

## Capacity planning

Start with Balanced, wired Ethernet and an SSD. For an eight-camera trial, a recent multi-core host with 8–16 GB of memory is a starting point for measurement. This is not a supported camera-count guarantee. Before buying hardware, test the actual codecs, bitrates, scene activity and simultaneous viewers. Allow headroom for HD transcoding and alert bursts.

| Budget | Example for eight feeds |
| --- | --- |
| Network | Eight 0.5 Mbit/s sub-streams use roughly 4 Mbit/s before overhead. That is about 1.8 GB/hour or 43.2 GB/day of traffic. With an on-site host it stays on the LAN. |
| Inference | Balanced targets 40 analyzed frames/s in aggregate. Maximum targets 96. Divide observed aggregate FPS by active camera count for a rough average, then inspect individual rates for starvation. |
| JPEG rings | Eight times 8 MiB gives a 64 MiB ring budget. Decoded frames, models, subprocesses, queued clips and browser memory are additional. |
| Evidence | At 200 clips/day averaging 2 MiB and 1,000 snapshots/day averaging 100 KiB, seven days require about 3.4 GiB before database and model files. Measure actual event volume. |

History and short event evidence default to seven days with a shared 10 GiB snapshot and clip budget. A background task runs at startup and about every five minutes. Age cleanup purges old history. Under size pressure it removes oldest managed media first and clears references, so newer database rows can survive without media. Budget extra space for SQLite, logs, models, temporary encoding and operating system updates. The configured cap is enforced periodically.

Continuous and event recording have separate age and size budgets shared across cameras. The recorder checks free space roughly every two seconds and runs cleanup about every 30 seconds while active. The ordinary retention loop handles storage while recording supervision is stopped. Expired hidden buffers are excluded before oldest-first eviction. Space checks are periodic, so leave headroom for unfinished files and concurrent exports.

## Storage and trust boundaries

The compatibility names below let existing installations keep their data after upgrading to DVRNest.

| Item | Location or handling |
| --- | --- |
| macOS state | `~/Library/Application Support/LocalCCTV` |
| Linux state | `~/.local/share/local-cctv` |
| History | SQLite in WAL mode, including camera metadata, rules, events, sightings, recording indexes, deliveries, audit and session records |
| Media | `snapshots/`, `clips/` and `recordings/` under the state directory. Database references can be absolute. |
| Device login | Username and endpoint in local state. Password in macOS Keychain when available on the default path, otherwise encrypted locally. |
| Notification destinations | Tokens and webhook URLs use encrypted local files. The chat ID is part of settings. |
| Runtime assets | Installer downloads go2rtc into `vendor/` and model weights into the model directory. Keep these outside Git. |

The dashboard stores an scrypt password hash and uses sessions with a 14-day lifetime. After five dashboard login failures the in-process guard pauses sign-in for 30 seconds. The separate DVR rejection policy stops at the first rejected login. Host, origin and loopback checks apply to requests and WebSockets. First setup must occur locally. Existing password-only sessions migrate to the built-in administrator. Named users have administrator or viewer access. Session tokens are stored as digests and permissions are resolved on each authenticated request. Removing a named user deletes their session records. The local audit log retains up to 5,000 entries.

The relay binds internal services to loopback using dynamically selected ports. Its API uses per-run credentials, the source endpoint requires a bearer value, and local RTSP uses opaque stream names. Configuration and input manifests are passed through pipes. Local RTSP paths alone are not an access-control boundary. Use a trusted host. The recorder leg uses RTSP over TCP without transport encryption. Protect the LAN and use encrypted private routing across untrusted networks.

The fallback encryption key is stored on the same host. Anyone who can read both key and encrypted files can recover those secrets. Protect OS accounts, backups and disks. Keep media private and choose retention suitable for the site. Review [SECURITY.md](../SECURITY.md) before deployment.

## Configuration and code map

Set options in the environment of the process launching DVRNest. The generated service captures supported overrides at installation. Review its definition after changing them.

| Variable | Meaning |
| --- | --- |
| `CCTV_DATA` | Use a private state directory. This bypasses default macOS Keychain use. |
| `CCTV_MODELS` | Preferred model directory. The detector also searches default and project model directories. |
| `CCTV_VENDOR` | Directory for go2rtc. Use the same value at setup and launch. |
| `CCTV_MAX_CHANNELS` | Discovery bound from 1 to 64, default 32. This is not a throughput guarantee. |
| `CCTV_TAILSCALE_HOST` | Exact approved HTTPS hostname ending in `.ts.net`, without scheme or path. |
| `CCTV_DETECTOR` | Trusted Python import in `module:factory` form. Set before both setup and launch to skip default weight downloads. |

A custom factory returns an object with `load(profile)`, `backend`, `device` and `detect(bgr_frame)`. Return a list of `cctv.tracker.Detection` objects with normalized `(x1, y1, x2, y2)` coordinates, confidence and object type. The factory executes local code. Use trusted packages only. Replacing the detector does not remove the default Python dependencies or change the dashboard's built-in class list.

| Responsibility | Source |
| --- | --- |
| CLI, startup and persistence | [CLI](../src/cctv/__main__.py), [service](../src/cctv/service.py), [database](../src/cctv/db.py) |
| API, forms and access checks | [app](../src/cctv/app.py), [forms](../src/cctv/forms.py), [guard](../src/cctv/guard.py), [secrets](../src/cctv/secrets.py) |
| Recorder and media | [DVR](../src/cctv/dvr.py), [relay](../src/cctv/go2rtc.py), [capture](../src/cctv/capture.py), [player](../src/cctv/web/player.js) |
| Recording and playback | [segment writer](../src/cctv/recording.py), [evidence](../src/cctv/evidence.py), [archive](../src/cctv/archive.py), [timeline](../src/cctv/web/playback.js) |
| Analysis | [engine](../src/cctv/engine.py), [detector](../src/cctv/detector.py), [tracker](../src/cctv/tracker.py), [rules](../src/cctv/rules.py) |
| Evidence and delivery | [clips](../src/cctv/clips.py), [retention](../src/cctv/retention.py), [notifications](../src/cctv/notify.py) |

## Commission a site

1. Confirm the authorized camera list, private network route and site clock. Use a dedicated live-view login. Start with external notifications disabled.
2. Check SD motion and detector FPS on every channel. Open HD on one camera, return to the grid and verify all channels recover.
3. Test a zone with an authorized walk-through and a line crossing in both directions. Verify the snapshot, post-event clip, acknowledgement and counts.
4. Close the browser, repeat a test event and reopen the dashboard to confirm unattended operation.
5. Install the [user service](operations.md#autostart-and-moving-to-linux) on the permanent host. Test restart and a planned reboot. Confirm the service runs after the intended boot or login sequence and the host stays awake.
6. Review an overnight interval for false positives, missed activity, disk growth and sustained CPU or memory pressure. Check remote access only after local acceptance passes.
