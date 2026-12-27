import { $, html, render, api, post, onSubmit, types, toast, dateTime } from "./ui.js";
import { socketURL } from "./player.js";
import { live } from "./live.js";
import { dvrFields, connectDvr, settings } from "./settings.js";

const app = $("app");
const brand = html`<div class="brand">
  <svg aria-hidden="true" viewBox="0 0 32 32" width="30" height="30" fill="none" stroke="currentColor" stroke-width="3">
    <path d="M3 12V4h8m10 0h8v8M3 20v8h8m10 0h8v-8"/>
    <circle cx="16" cy="16" r="6.5"/>
  </svg>DVRNest</div>`;

let dispose;

function gate(setup, host) {
  dispose?.();
  dispose = null;
  render(app, html`<main class="gate">
    <form method="post" class="panel stack" id="access">
      ${brand}
      ${setup ? html`
        <h1>Connect your cameras</h1>
        <p>Create a password for this dashboard. For the DVR, use the device login, which may differ from your iCMOB account.</p>
        <label>Dashboard password<input type="password" name="dashboard_password" autocomplete="new-password" required minlength="8" placeholder="At least 8 characters"></label>
        <hr>
        ${dvrFields({ dvr_host: host }, true)}` : html`
        <h1>Sign in</h1>
        <label>Dashboard password<input type="password" name="password" autocomplete="current-password" required></label>`}
      <output role="status"></output>
      <button class="primary" type="submit">${setup ? "Detect cameras" : "Open dashboard"}</button>
      <small>Video is processed on the dashboard computer.</small>
    </form>
  </main>`);
  if (setup) connectDvr($("access"), null, dashboard);
  else onSubmit($("access"), async (_, data) => {
    await post("login", { password: data.get("password") });
    await dashboard();
  }, "Signing in…");
}

const login = () => gate(false);
window.addEventListener("session-expired", login);
const views = ["Live", "Sightings", "Alerts", "Timeline", "Settings"];

async function dashboard(result) {
  const initial = await api("status");
  dispose?.();
  render(app, html`
    <header class="top">
      ${brand}
      <nav>${views.map(view => html`<button>${view}</button>`)}</nav>
      <div class="actions">
        <span id="armed"></span>
        <button id="toggle"></button>
        <button id="logout">Log out</button>
      </div>
    </header>
    <div class="bar">
      <span id="connection" role="status" class="warn">Connecting…</span><span id="resources"></span>
    </div>
    <div class="banner" id="warning" role="alert" hidden></div>
    <main id="page"></main>
    <div id="notice" role="status"></div>`);

  let status = initial, viewer, socket, reconnect, polling, closed = false, serial = 0;
  function update(next) {
    if (closed) return;
    status = next;
    $("armed").textContent = (next.armed ? "Armed" : "Disarmed") + (next.arm_mode === "schedule" ? " · Schedule" : "");
    $("armed").className = next.armed ? "good" : "warn";
    $("toggle").textContent = next.armed ? "Disarm" : "Arm";
    const r = next.resources || {};
    const backend = next.auth_failed || next.stream_error ? "Video paused"
      : next.model_error ? "Detection unavailable"
      : next.model_ready === false ? "Starting detection…" : next.backend;
    $("resources").textContent = [
      backend, (next.detect_fps || 0) + " detection fps", (r.rss_mb || 0) + " MB",
      "CPU " + Math.round(r.cpu_percent || 0) + "%",
    ].join("  ·  ");
    const warning = next.auth_failed
      ? "DVR login failed. Automatic retries are paused. Check the device login in Settings."
      : next.stream_error || next.model_error || "";
    $("warning").textContent = warning;
    $("warning").hidden = !warning;
    viewer?.update(next);
  }
  function connection(message, healthy = false) {
    const indicator = $("connection");
    indicator.textContent = message;
    indicator.className = healthy ? "good" : "warn";
  }
  async function refresh() {
    const id = ++serial;
    try {
      const next = await api("status");
      if (id === serial && !closed) {
        update(next);
        if (socket?.readyState === 1) connection("Dashboard connected", true);
        else connection("Reconnecting to alerts…");
      }
    } catch {
      if (!closed && id === serial) connection("Dashboard disconnected · Retrying");
    }
  }
  function connect() {
    socket = new WebSocket(socketURL("/api/ws"));
    socket.onopen = () => { if (!closed) connection("Dashboard connected", true); };
    socket.onclose = event => {
      if (closed) return;
      if (event.code === 4401) return login();
      connection("Reconnecting to alerts…");
      reconnect = setTimeout(connect, 2500);
    };
    socket.onmessage = event => {
      if (closed) return;
      const msg = JSON.parse(event.data);
      if (msg.type === "overlay") viewer?.overlay(msg);
      if (msg.type === "alert" || msg.type === "clip") {
        if (msg.type === "alert") toast(msg.title + " · " + msg.detail);
        if ($("alerts")) loadAlerts($("alerts")).catch(err => toast(err.message));
      }
    };
  }
  dispose = () => {
    closed = true;
    viewer?.close();
    clearInterval(polling);
    clearTimeout(reconnect);
    socket?.close();
  };
  function navigate(view, selected = null) {
    if (closed) return;
    viewer?.close();
    viewer = null;
    document.querySelectorAll("nav button").forEach(b => b.setAttribute("aria-current", b.textContent === view ? "page" : "false"));
    const page = document.createElement("section");
    $("page").replaceChildren(page);
    window.scrollTo(0, 0);
    page.textContent = "Loading…";
    const failed = err => { page.textContent = err.message; };
    if (view === "Live") viewer = live(page, status, selected, id => navigate("Live", id), login);
    if (view === "Sightings") sightings(page).catch(failed);
    if (view === "Alerts") alerts(page).catch(failed);
    if (view === "Timeline") timeline(page).catch(failed);
    if (view === "Settings") settings(page, async result => {
      await refresh();
      navigate("Live");
      toast(result.warning || "Connected to " + result.channels.length + " camera(s)");
    }, refresh, status.auth_failed).catch(failed);
  }
  document.querySelectorAll("nav button").forEach(b => { b.onclick = () => navigate(b.textContent); });
  $("logout").onclick = async () => {
    try { await post("logout"); if (!closed) login(); }
    catch (err) { toast(err.message); }
  };
  $("toggle").onclick = async event => {
    const button = event.currentTarget;
    if (status.arm_mode === "schedule" && !confirm("Override the schedule until you re-enable it in Settings?")) return;
    button.disabled = true;
    try {
      await post("arm", { arm_mode: status.armed ? "disarmed" : "armed" });
      await refresh();
      if (!closed && $("mode")) $("mode").value = status.arm_mode;
    } catch (err) { toast(err.message); }
    finally { button.disabled = false; }
  };
  async function sightings(page) {
    render(page, html`
      <div class="heading"><h1>Sightings</h1></div>
      <form class="filters" id="filter">
        <label>Search<input name="q" type="search" placeholder="Type, camera or ID"></label>
        <label>Camera<select name="camera_id"><option value="">All cameras</option>
          ${status.cameras.map(c => html`<option value="${c.id}">${c.name}</option>`)}</select></label>
        <label>Object<select name="object_type"><option value="">All types</option>
          ${types.map(type => html`<option>${type}</option>`)}</select></label>
        <label>From<input type="datetime-local" name="start"></label>
        <label>Until<input type="datetime-local" name="end"></label>
        <button type="submit" class="primary">Search</button><output role="status"></output>
      </form>
      <div class="panel table">
        <table><thead><tr><th>Snapshot</th><th>Time</th><th>Camera</th><th>Object</th><th>ID</th><th>Duration</th></tr></thead>
        <tbody id="rows"></tbody></table>
      </div>`);
    const rows = $("rows");
    onSubmit($("filter"), async (_, data) => {
      const query = new URLSearchParams();
      for (const [key, value] of data) {
        if (value) query.set(key, ["start", "end"].includes(key) ? new Date(value).getTime() / 1000 : value);
      }
      const result = await api("sightings?" + query);
      render(rows, result.length ? result.map(row => html`
        <tr><td>${row.snapshot_path ? thumbnail("sighting", row.id) : "—"}</td>
        <td>${dateTime(row.started_at)}</td><td>${row.camera_name}</td><td>${row.object_type}</td>
        <td>#${row.track_id}</td><td>${row.duration == null ? "Live" : row.duration.toFixed(1) + " s"}</td></tr>`)
        : html`<tr><td colspan="6">No sightings found.</td></tr>`);
    }, "Searching…");
    $("filter").requestSubmit();
  }
  update(initial);
  navigate("Live");
  connect();
  if (result?.warning) toast(result.warning);
  polling = setInterval(refresh, 5000);
}

function thumbnail(kind, id) {
  const path = "/api/media/" + kind + "/" + Number(id);
  return html`<a href="${path}" target="_blank" rel="noopener">
    <img class="thumb" alt="Open snapshot" loading="lazy" src="${path}"></a>`;
}

async function alerts(page) {
  render(page, html`
    <div class="heading"><h1>Alerts</h1><button id="reload">Refresh</button></div>
    <div class="stack" id="alerts"></div>`);
  const list = $("alerts");
  $("reload").onclick = () => loadAlerts(list).catch(err => toast(err.message));
  await loadAlerts(list);
}
async function loadAlerts(list) {
  const items = await api("alerts");
  if (!list.isConnected) return;
  render(list, items.length ? items.map(a => html`
    <article class="panel alert">
      ${a.snapshot_path ? thumbnail("snapshot", a.id) : ""}
      <div>
        <small>${a.camera_name || "System"} · ${dateTime(a.created_at)}</small>
        <h2>${a.title}</h2>
        <p>${a.detail}</p>
        ${a.clip_path ? html`<a href="/api/media/clip/${Number(a.id)}" target="_blank" rel="noopener">Play clip ↗</a>` : ""}
      </div>
      ${a.acknowledged ? html`<small>Acknowledged</small>` : html`<button data-ack="${a.id}">Acknowledge</button>`}
    </article>`) : "No alerts yet.");
  for (const button of list.querySelectorAll("[data-ack]")) {
    button.onclick = async () => {
      button.disabled = true;
      try {
        await post("alerts/" + Number(button.dataset.ack) + "/ack");
        await loadAlerts(list);
      } catch (err) { button.disabled = false; toast(err.message); }
    };
  }
}

async function timeline(page) {
  const [events, stats] = await Promise.all([api("timeline"), api("stats/daily")]);
  const counts = [...stats.sightings, ...stats.alerts];
  render(page, html`
    <div class="heading"><h1>Timeline</h1></div>
    <div class="columns timeline">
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
      </section>
    </div>`);
}

async function boot() {
  const info = await api("bootstrap");
  if (!info.setup_complete && location.hostname.endsWith(".ts.net")) {
    render(app, html`<main class="gate"><div class="panel stack">${brand}
      <p>Finish setup on the dashboard computer at http://127.0.0.1:8787, then reload this page.</p>
      <a href="/">Reload dashboard</a></div></main>`);
    return;
  }
  if (!info.setup_complete) return gate(true, info.default_host);
  if (!info.authenticated) return login();
  await dashboard();
}
boot().catch(err => {
  if (!$("access")) render(app, html`<main class="gate"><div class="panel stack">${brand}
    <p class="error">${err.message}</p><a href="/">Reload dashboard</a></div></main>`);
});
