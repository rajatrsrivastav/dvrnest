import { $, api, dateTime, html, onSubmit, post, render, toast, types } from "./ui.js";

function snapshot(kind, id) {
  const path = "/api/media/" + kind + "/" + Number(id);
  return html`<div class="snapshot">
    <a href="${path}" target="_blank" rel="noopener"><img class="thumb" alt="Open snapshot" loading="lazy" src="${path}"></a>
    <a href="${path}?download=true" download>Save image</a></div>`;
}

function filters(cameras, alerts) {
  return html`<form class="filters" id="filter">
    <label>Search<input name="q" type="search" placeholder="${alerts ? "Rule or message" : "Type, camera or ID"}"></label>
    <label>Camera<select name="camera_id"><option value="">All cameras</option>
      ${cameras.map(c => html`<option value="${c.id}">${c.name}</option>`)}</select></label>
    <label>Object<select name="object_type"><option value="">All objects</option>
      ${types.map(type => html`<option>${type}</option>`)}</select></label>
    ${alerts ? html`<label>Alert<select name="kind"><option value="">All alerts</option>
      ${["zone", "line", "loiter", "crowd", "offline", "tamper"].map(k => html`<option>${k}</option>`)}</select></label>` : ""}
    <label>From<input type="datetime-local" name="start"></label>
    <label>Until<input type="datetime-local" name="end"></label>
    <button type="submit" class="primary">Search</button><output role="status"></output>
  </form>`;
}

function alertRow(a, admin) {
  return html`<article class="panel alert">
    ${a.snapshot_path ? snapshot("snapshot", a.id) : ""}
    <div class="copy">
      <small>${a.camera_name || "System"} · ${dateTime(a.created_at)}</small>
      <h2>${a.title}</h2>
      <p>${a.detail}</p>
      ${(a.deliveries || []).map(d => html`<small class="delivery ${["failed", "dropped", "interrupted", "cancelled"].includes(d.status) ? "error" : ""}">
        ${d.destination} · ${d.status} · ${d.attempts} ${d.attempts === 1 ? "attempt" : "attempts"}
      </small>`)}
      <div class="row links">
        ${a.camera_id ? jump(a.camera_id, a.created_at) : ""}
        ${a.clip_path ? html`<a href="/api/media/clip/${Number(a.id)}" target="_blank" rel="noopener">Play clip ↗</a>
          <a href="/api/media/clip/${Number(a.id)}?download=true" download>Save clip</a>` : ""}
        <a href="/api/incident/${Number(a.id)}" download>Incident ZIP</a>
      </div>
    </div>
    ${a.acknowledged ? html`<small>Acknowledged</small>` : admin
        ? html`<button data-ack="${a.id}">Acknowledge</button>` : html`<small class="warn">Unacknowledged</small>`}
  </article>`;
}

function jump(camera, time) {
  return html`<button class="link" data-at="${time}" data-cam="${camera}">Playback</button>`;
}

function sightingRow(s) {
  return html`<tr><td>${s.snapshot_path ? snapshot("sighting", s.id) : "—"}</td>
    <td>${dateTime(s.started_at)}</td><td>${s.camera_name}</td><td>${s.object_type} #${s.track_id}</td>
    <td>${s.duration == null ? "Live" : s.duration.toFixed(1) + " s"}</td>
    <td>${jump(s.camera_id, s.started_at)}</td></tr>`;
}

export function activity(page, status, alerts, openPlayback) {
  render(page, html`
    <div class="heading"><h1>${alerts ? "Alerts" : "Sightings"}</h1>
      <div class="row">${alerts ? html`<a id="csv" download>CSV · up to 10,000 alerts</a>` : ""}<button id="reload">Refresh</button></div>
    </div>
    ${filters(status.cameras, alerts)}
    <p class="query-note">Up to ${alerts ? 500 : 200} newest matches</p>
    ${alerts ? html`<div class="stack" id="alerts"></div>` : html`<div class="panel table">
      <table class="sightings"><thead><tr><th>Snapshot</th><th>Time</th><th>Camera</th><th>Object</th><th>Duration</th><th>History</th></tr></thead>
      <tbody id="rows"></tbody></table></div>`}`);
  const form = $("filter"), rows = $(alerts ? "alerts" : "rows");
  const csv = $("csv");
  let filter = "", sequence = 0, timer;
  async function load() {
    const serial = ++sequence;
    const items = await api((alerts ? "alerts?" : "sightings?") + filter);
    if (!rows.isConnected || serial !== sequence) return;
    if (csv) csv.href = "/api/alerts.csv?" + filter;
    if (alerts) {
      render(rows, items.length ? items.map(a => alertRow(a, status.role === "admin")) : "No alerts found.");
      clearTimeout(timer);
      // A notification may still be pending after the snapshot becomes available.
      if (items.some(a => a.deliveries?.some(d => /pend|retry|queue|sending/i.test(d.status)))) {
        timer = setTimeout(changed, 4000);
      }
    } else {
      render(rows, items.length ? items.map(sightingRow) : html`<tr><td colspan="6">No sightings found.</td></tr>`);
    }
  }
  function changed() {
    if (!alerts || !rows.isConnected) return;
    clearTimeout(timer);
    timer = setTimeout(() => load().catch(err => toast(err.message)), 250);
  }
  onSubmit(form, async (_, data) => {
    const query = new URLSearchParams();
    for (const [key, value] of data) {
      if (value) query.set(key, ["start", "end"].includes(key) ? new Date(value).getTime() / 1000 : value);
    }
    if (query.has("start") && query.has("end") && Number(query.get("start")) >= Number(query.get("end"))) {
      throw new Error("Choose an end after the start.");
    }
    filter = query.toString();
    await load();
  }, "Searching…");
  rows.onclick = async event => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.dataset.at) return openPlayback(Number(button.dataset.cam), Number(button.dataset.at));
    if (!button.dataset.ack) return;
    button.disabled = true;
    try {
      await post("alerts/" + Number(button.dataset.ack) + "/ack");
      if (rows.isConnected) await load();
    } catch (err) { button.disabled = false; toast(err.message); }
  };
  $("reload").onclick = () => form.requestSubmit();
  form.requestSubmit();
  return { changed, close() { ++sequence; clearTimeout(timer); } };
}
