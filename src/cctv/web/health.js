import { $, api, dateTime, html, render } from "./ui.js";

const size = bytes => bytes >= 1024**3 ? (bytes / 1024**3).toFixed(1) + " GiB"
  : Math.round((bytes || 0) / 1024**2) + " MiB";

export function storage(r) {
  return html`<div class="storage">
    <div><small>Disk free</small><strong class="${r.low_disk ? "warn" : "good"}">${size(r.free_bytes)}</strong></div>
    <div><small>Recordings</small><strong>${size(r.used_bytes)}</strong></div>
    <div><small>Continuous</small><strong>${size(r.continuous_bytes)}</strong></div>
    <div><small>Event</small><strong>${size(r.event_bytes)}</strong></div>
  </div>`;
}

export function health(page, initial) {
  render(page, html`<div class="heading"><h1>System health</h1><small>Signed in as ${initial.username} · ${initial.role}</small></div>
    <div class="stack"><section class="stack" id="health"></section><section class="columns timeline" id="summary"></section></div>`);
  const health = $("health"), summary = $("summary");
  function update(status) {
    const r = status.recording;
    const readers = new Map(r.cameras.map(c => [c.camera_id, c]));
    render(health, html`<section class="panel stack">
        <div class="row"><h2>Camera status</h2>
          <small>${status.backend} · ${status.device} · ${status.detect_fps} detection fps</small></div>
        <div class="camera-list">${status.cameras.map(c => {
          const reader = readers.get(c.id);
          return html`<div class="sensor">
            <div><strong>${c.name}</strong><small class="${c.online ? "good" : "warn"}">${!c.enabled ? "Disabled" : c.online ? "Online" : "Offline"}</small></div>
            <div>${c.fps} fps<small>${c.decode || "No decoder"}</small></div>
            <div>${reader?.mode || "off"}<small>${reader?.state || "off"} · ${size(reader?.bytes)}</small></div>
            <div><small>Last frame</small>${c.last_seen ? dateTime(c.last_seen) : "—"}</div>
          </div>`;
        })}</div>
      </section>
      <section class="panel stack"><h2>Recording storage</h2>${storage(r)}</section>`);
  }
  update(initial);
  Promise.all([api("timeline"), api("stats/daily")]).then(([events, stats]) => {
    if (!page.isConnected) return;
    const counts = [...stats.sightings, ...stats.alerts];
    render(summary, html`
      <section class="panel stack">
        <h2>Today</h2>
        <div class="stat">Line crossings <strong>${stats.line_crossings_today}</strong></div>
        ${counts.map(s => html`<div class="stat">${s.object_type ? s.object_type + " sightings" : s.kind + " alerts"} <strong>${s.n}</strong></div>`)}
        ${stats.by_camera?.length ? html`<h2>Sightings by camera</h2>
          ${stats.by_camera.map(c => html`<div class="stat">${c.name}<strong>${c.n}</strong></div>`)}` : ""}
      </section>
      <section class="panel stack">
        <h2>Last 24 hours</h2>
        ${events.length ? events.map(e => html`<div class="event"><small>${dateTime(e.created_at)} · ${e.camera_name || "System"}</small>
          <div><strong>${e.kind}</strong> · ${e.detail}</div></div>`) : "No activity recorded."}
      </section>`);
  }).catch(err => { summary.textContent = err.message; });
  return { update };
}
