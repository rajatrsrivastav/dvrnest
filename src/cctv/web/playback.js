import { $, api, html, onSubmit, render, toast } from "./ui.js";
import { chart, dayBounds, localStamp, markers, segmentAt } from "./timeline.js";

const clock = time => localStamp(time).slice(11);

function reset(video) {
  video.pause();
  video.removeAttribute("src");
  video.load();
}

export function playback(page, status, jump) {
  const cameras = status.cameras;
  const initial = jump?.camera ?? cameras.find(c => c.enabled)?.id ?? cameras[0]?.id;
  const admin = status.role === "admin";
  const now = Date.now() / 1000;
  if (!initial) {
    page.textContent = "No cameras available for playback.";
    return;
  }
  render(page, html`
    <div class="heading"><h1>Playback</h1><small>Times in ${Intl.DateTimeFormat().resolvedOptions().timeZone}</small></div>
    <form class="filters playback-filter" id="dates">
      <label>Camera<select name="camera" required>${cameras.map(c => html`<option value="${c.id}" ${initial === c.id ? "selected" : ""}>${c.name}</option>`)}</select></label>
      <label>Date<input type="date" name="date" required value="${localStamp(jump?.time ?? now).slice(0,10)}"></label>
      <button type="submit">Refresh</button>
      <output role="status"></output>
    </form>
    <div class="playback-layout">
      <div class="stack">
        <article class="panel playback-panel">
          <div class="screen">
            <video id="recorded" controls playsinline muted preload="metadata" aria-label="Recorded video"></video>
            <p role="status" id="empty">Looking for recordings…</p>
          </div>
          <div class="row transport">
            <strong id="playhead"></strong>
            <small id="source"></small>
            <label>Speed <select id="speed">${[0.5, 1, 1.5, 2, 4].map(rate =>
              html`<option value="${rate}" ${rate === 1 ? "selected" : ""}>${rate}×</option>`)}</select></label>
          </div>
          <div id="day"></div>
          <form id="seek" class="row" hidden>
            <label>Jump to<input type="time" required step="1" name="time"></label>
            <button type="submit">Go</button>
            <output role="status" class="error"></output>
          </form>
        </article>
        <details class="panel" id="export-box">
          <summary>Export local recording</summary>
          <p>Download up to 30 minutes as an MP4. Pick a continuous recorded interval. Export converts HEVC if your browser cannot play it.</p>
          <form class="stack" id="export" method="get" action="/api/export" target="_blank" rel="noopener">
            <label>From<input type="datetime-local" id="from" step="1" required></label>
            <label>Until<input type="datetime-local" id="until" step="1" required></label>
            <input type="hidden" name="camera_id"><input type="hidden" name="start"><input type="hidden" name="end">
            <output role="status" class="error"></output>
            <button type="submit">Download MP4</button>
          </form>
        </details>
        ${admin ? html`<div id="archive"></div>` : ""}
      </div>
      <aside class="panel history">
        <div class="heading"><h2>Browse day</h2><select id="browse" aria-label="Filter timeline">
          <option value="">All items</option><option value="recording">Recordings</option>
          <option value="alert">Alerts</option><option value="sighting">Sightings</option>
          <optgroup id="objects" label="Sightings by object"></optgroup>
        </select></div>
        <div id="markers"></div>
      </aside>
    </div>`);

  const video = $("recorded"), empty = $("empty"), head = $("playhead"), source = $("source");
  const dates = $("dates"), speed = $("speed"), day = $("day"), browse = $("browse"), list = $("markers");
  const seek = $("seek");
  const exportForm = $("export"), exportBox = $("export-box");
  let segments = [], events = [], current, start, end, camera, track, target = jump?.time;
  let request, archive, generation = 0, selectedTime, scrubbing = false;

  function clear() {
    current = null;
    scrubbing = false;
    video.onloadedmetadata = video.onended = video.onerror = video.ontimeupdate = null;
    reset(video);
    source.textContent = "";
    empty.hidden = false;
  }
  function position(time) {
    if (scrubbing) return;
    selectedTime = time;
    head.textContent = clock(time);
    if (!track) return;
    track.value = Math.floor(time);
    track.setAttribute("aria-valuetext", head.textContent);
  }
  function locate(at, play = true, next = null) {
    const item = next ?? segmentAt(segments, at);
    archive?.cancel();
    clear();
    position(at);
    if (!item) {
      exportBox.open = false;
      empty.textContent = segments.length ? "No local video at this time. Choose a recorded range."
        : "No local recording for this day.";
      return;
    }
    current = item;
    if (exportBox.open && !next) rangeDefaults();
    const offset = Math.max(0, at - item.start);
    source.textContent = "Local · " + item.mode;
    empty.textContent = "Loading recording…";
    video.onerror = () => {
      empty.hidden = false;
      empty.textContent = "Video expired or unsupported by this browser. Refresh or try an export.";
    };
    video.onloadedmetadata = () => {
      empty.hidden = true;
      const duration = Number.isFinite(video.duration) ? video.duration : item.end - item.start;
      video.currentTime = Math.min(offset, Math.max(0, duration - 0.05));
      video.playbackRate = Number(speed.value);
      if (play) video.play().catch(() => { if (current === item) toast("Press play to continue."); });
    };
    video.ontimeupdate = () => position(item.start + video.currentTime);
    video.onended = () => {
      const next = segments[segments.indexOf(item) + 1];
      if (next && Math.abs(next.start - item.end) <= 0.1 && next.start < end) locate(next.start, true, next);
      else if (next) source.textContent = "Gap · Next recording at " + clock(next.start);
    };
    video.src = "/api/media/recording/" + Number(item.id);
  }
  seek.onsubmit = event => {
    event.preventDefault();
    const time = seek.elements.time.value;
    const stamp = dates.elements.date.value + "T" + (time.length === 5 ? time + ":00" : time);
    const at = new Date(stamp).getTime() / 1000;
    const message = seek.querySelector("output");
    if (!Number.isFinite(at) || at < start || at >= end || localStamp(at) !== stamp) {
      message.textContent = "Choose a valid local time for this day.";
      return;
    }
    message.textContent = "";
    locate(at);
  };
  speed.onchange = () => { video.playbackRate = Number(speed.value); };
  function visibleEvents() {
    return events.filter(item => !browse.value || item.type === browse.value || item.object === browse.value);
  }
  function draw() {
    const paths = chart(start, end, segments, visibleEvents());
    render(day, html`
      <div class="scrub">
        <svg viewBox="0 0 10000 40" preserveAspectRatio="none" aria-hidden="true">
          <path d="${paths.ranges}" stroke="currentColor" stroke-width="8"></path>
          <path d="${paths.alerts}" stroke="#ffcb75" stroke-width="24"></path>
          <path d="${paths.sightings}" stroke="#9fbdff" stroke-width="18"></path>
        </svg>
        <input type="range" min="${start}" max="${end - 1}" aria-label="Seek within day">
      </div>
      <div class="ticks">${[0, 1, 2, 3].map(i => html`<span>${clock(start + (end - start) * i / 4).slice(0, 5)}</span>`)}<span>24:00</span></div>
      <div class="row legend"><span class="recording">${segments.length} segments</span>
        <span class="alarm">Alerts</span><span class="sighting">Sightings</span></div>`);
    track = day.querySelector("input");
    track.oninput = () => {
      scrubbing = true;
      video.pause();
      head.textContent = clock(Number(track.value));
    };
    track.onchange = () => locate(Number(track.value));
  }
  function renderList() {
    const ranges = segments.map(s => ({
      type: "recording", time: Math.max(s.start, start), label: "Recording to " + clock(s.end),
    }));
    const items = visibleEvents();
    if (!browse.value || browse.value === "recording") items.push(...ranges);
    items.sort((a, b) => a.time - b.time);
    let count = 0;
    list.replaceChildren();
    function more() {
      const batch = items.slice(count, count + 100);
      count += batch.length;
      const container = document.createElement("div");
      render(container, html`${batch.map(item => html`<button class="moment ${item.type === "alert" ? "alarm" : item.type}" data-time="${item.time}">
        <time>${clock(item.time)}</time><span>${item.label}</span></button>`)}`);
      list.append(container);
      if (count < items.length) {
        const button = document.createElement("button");
        button.textContent = "Load more";
        button.onclick = () => { button.remove(); more(); };
        list.append(button);
      }
    }
    if (items.length) more();
    else list.textContent = "No items for this selection.";
  }
  list.onclick = event => {
    const button = event.target.closest("button[data-time]");
    if (button) {
      locate(Number(button.dataset.time));
      if (video.getBoundingClientRect().top < 0) video.scrollIntoView({ block: "start" });
    }
  };
  browse.onchange = () => {
    renderList();
    if (track) {
      draw();
      position(selectedTime);
    }
  };
  function rangeDefaults() {
    const from = Math.ceil(selectedTime ?? start);
    const to = Math.floor(Math.min(from + 60, end, current?.end ?? Infinity));
    $("from").value = localStamp(from);
    $("until").value = to > from ? localStamp(to) : "";
  }
  exportBox.ontoggle = () => { if (exportBox.open) rangeDefaults(); };
  exportForm.onsubmit = event => {
    const a = new Date($("from").value).getTime() / 1000, b = new Date($("until").value).getTime() / 1000;
    const output = exportForm.querySelector("output");
    if (!(b > a && b - a <= 1800)) {
      event.preventDefault();
      output.textContent = "Choose a positive interval of at most 30 minutes.";
      return;
    }
    output.textContent = "";
    exportForm.elements.camera_id.value = camera;
    exportForm.elements.start.value = a;
    exportForm.elements.end.value = b;
  };

  function playArchive(url, time) {
    clear();
    position(time);
    source.textContent = "DVR archive";
    empty.hidden = true;
    video.onloadedmetadata = () => {
      video.playbackRate = Number(speed.value);
      video.play().catch(() => toast("Press play to continue."));
    };
    video.ontimeupdate = () => position(time + video.currentTime);
    video.onerror = () => { empty.hidden = false; empty.textContent = "This browser cannot play the archive video."; };
    video.src = url;
  }

  async function load() {
    const id = ++generation;
    request?.abort();
    request = new AbortController();
    const first = target;
    target = undefined;
    archive?.close();
    clear();
    head.textContent = "";
    empty.textContent = "Looking for recordings…";
    day.replaceChildren();
    list.replaceChildren();
    track = null;
    segments = events = [];
    exportBox.open = false;
    exportBox.hidden = true;
    exportForm.querySelector("output").textContent = "";
    seek.hidden = true;
    seek.querySelector("output").textContent = "";
    camera = Number(dates.elements.camera.value);
    ({ start, end } = dayBounds(dates.elements.date.value));
    if (!Number.isFinite(start)) throw new Error("Choose a date.");
    let data;
    try {
      const query = new URLSearchParams({ camera_id: camera, start, end });
      data = await api("playback?" + query, { signal: request.signal });
    } finally {
      if (admin && page.isConnected && id === generation) {
        const at = first ?? Math.min(Date.now() / 1000 - 60, start + 43200);
        archive = archivePanel($("archive"), status, camera, at, playArchive);
      }
    }
    if (!page.isConnected || id !== generation) return;
    segments = data.segments.sort((a, b) => a.start - b.start);
    events = markers(data.alerts, data.sightings);
    const objects = [...new Set(data.sightings.map(s => s.object_type))].sort();
    const previous = browse.value;
    const group = $("objects");
    render(group, objects.map(type => html`<option>${type}</option>`));
    group.hidden = !objects.length;
    if (objects.includes(previous)) browse.value = previous;
    draw();
    renderList();
    exportBox.hidden = !segments.length;
    const at = first ?? Math.max(start, segments[0]?.start ?? start);
    seek.hidden = !segments.length;
    seek.elements.time.value = clock(at);
    locate(at, first != null);
  }
  const run = () => {
    dates.querySelector("output").textContent = "";
    load().catch(err => {
      if (!page.isConnected || err.name === "AbortError") return;
      empty.textContent = err.message;
      list.textContent = "Unable to load history.";
    });
  };
  dates.onsubmit = event => { event.preventDefault(); run(); };
  dates.onchange = () => { if (dates.checkValidity()) run(); };
  run();
  return {
    update(next) {
      const blocked = s => s.auth_failed || s.archive === "blocked";
      if (admin && blocked(next) && !blocked(status)) {
        archive?.close();
        archive = archivePanel($("archive"), next);
      }
      status = next;
    },
    close() { ++generation; request?.abort(); archive?.close(); clear(); },
  };
}

function archivePanel(container, status, camera, at, play) {
  if (status.cameras.find(c => c.id === camera)?.source_type === "xiaomi") {
    container.replaceChildren();
    return;
  }
  let state = status.auth_failed ? "blocked" : status.archive?.state || status.archive || "unknown";
  let url, request;
  function cancel() {
    request?.abort();
    if (url) URL.revokeObjectURL(url);
    url = null;
  }
  function close() {
    cancel();
    container.replaceChildren();
  }
  function unavailable(message) {
    render(container, html`<p class="panel">${message}</p>`);
    return { close, cancel };
  }
  if (state === "blocked") return unavailable("Archive access paused. Check your DVR login in Settings.");
  if (state === "unsupported") return unavailable("No playback at the tested time. Check the recording and clock before rescanning in Settings.");
  render(container, html`<details class="panel">
    <summary>DVR archive</summary>
    <p>Check a time you know was recorded. Times are entered in this browser’s time zone. The DVR query defaults to UTC. Set the recorder zone only if needed.</p>
    <form class="stack" method="post">
      <label>Start<input type="datetime-local" step="1" required name="start" value="${localStamp(at)}"></label>
      <div class="pair">
        <label>Length (seconds)<input type="number" value="30" name="duration" min="1" max="120" required></label>
        <label>Recorder zone<input name="timezone" type="text" placeholder="UTC" maxlength="64"></label>
      </div>
      <output role="status"></output>
      <button type="submit">${state === "available" ? "Play archive" : "Check archive support"}</button>
    </form>
  </details>`);
  const form = container.querySelector("form"), submit = form.querySelector("button");
  onSubmit(form, async (_, data) => {
    const start = new Date(data.get("start")).getTime() / 1000;
    const end = start + Number(data.get("duration"));
    if (end > Date.now() / 1000) throw new Error("Select a time range entirely in the past.");
    const body = { camera_id: camera, start, end, timezone: data.get("timezone").trim() || "UTC" };
    const probe = state !== "available";
    request = new AbortController();
    const res = await fetch(probe ? "/api/archive/probe" : "/api/archive/play", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body), signal: request.signal,
    });
    if (!form.isConnected) return;
    if (res.status === 401) {
      window.dispatchEvent(new Event("session-expired"));
      return;
    }
    if (probe || !res.ok) {
      const result = await res.json().catch(() => ({}));
      if (!form.isConnected) return;
      if (!res.ok) throw new Error(result.detail || "Archive unavailable.");
      state = result.state || result.archive;
      if (state === "unsupported") return unavailable(result.detail || "No archive playback available.");
      if (state === "available") submit.textContent = "Play archive";
      toast(result.detail || (state === "available" ? "Archive playback available" : "Could not confirm support."));
      return;
    }
    const blob = await res.blob();
    if (!form.isConnected || request.signal.aborted) return;
    if (url) URL.revokeObjectURL(url);
    url = URL.createObjectURL(blob);
    play(url, start);
  }, "Reading the archive. This may take as long as the selected interval.");
  return { close, cancel };
}
