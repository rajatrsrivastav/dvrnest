import { $, html, render, api, post, onSubmit, toast, cameraNotice } from "./ui.js";
import { xiaomi } from "./xiaomi.js";
import { socketURL } from "./player.js";
import { live } from "./live.js";
import { dvrFields, connectDvr, recorderLogin, settings } from "./settings.js";
import { activity } from "./activity.js";
import { playback } from "./playback.js";
import { health } from "./health.js";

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
    <div class="access stack">
    <form method="post" class="panel stack" id="access">
      ${brand}
      ${setup ? html`
        <h1>Connect your cameras</h1>
        <p>Create a password for this dashboard. For the DVR, use the device login, which may differ from your iCMOB account.</p>
        <label>Dashboard password<input type="password" name="dashboard_password" autocomplete="new-password" required minlength="8" placeholder="At least 8 characters"></label>
        <hr>
        <label>Camera source<select id="source"><option value="dvr">CP Plus / Dahua DVR</option>
          <option value="mi">Xiaomi Mi Home</option><option value="both">DVR and Xiaomi</option></select></label>
        <fieldset id="recorder" class="stack">${dvrFields({ dvr_host: host }, true)}</fieldset>` : html`
        <h1>Sign in to DVRNest</h1>
        <p>Use your dashboard account. If the recorder rejected its login, an administrator can reconnect after signing in.</p>
        <label>Dashboard username<input type="text" name="username" autocomplete="username" placeholder="admin" autocapitalize="none" maxlength="32" spellcheck="false"></label>
        <label>Dashboard password<input type="password" name="password" autocomplete="current-password" required></label>`}
      <output role="status"></output>
      ${setup ? "" : html`<button class="primary" type="submit">Open dashboard</button>`}
      <small>Video is processed on the dashboard computer.</small>
    </form>
    ${setup ? html`<section class="panel stack mi" id="mi" hidden></section>
      <button form="access" id="finish" class="primary" type="submit">Finish setup</button>` : ""}
    </div>
  </main>`);
  if (setup) {
    const form = $("access");
    const devices = xiaomi($("mi"), form.elements.dashboard_password);
    $("source").onchange = () => {
      $("recorder").hidden = $("recorder").disabled = $("source").value === "mi";
      $("mi").hidden = $("source").value === "dvr";
    };
    connectDvr(form, null, dashboard, () => $("mi").hidden ? null : devices());
  }
  else onSubmit($("access"), async (_, data) => {
    await post("login", { username: data.get("username").trim() || "admin", password: data.get("password") });
    await dashboard();
  }, "Signing in…");
}

const login = () => gate(false);
window.addEventListener("session-expired", login);

async function dashboard(result) {
  const initial = await api("status");
  const admin = initial.role === "admin";
  const views = ["Live", "Playback", "Alerts", "Sightings", "Health"];
  if (admin) views.push("Settings");
  dispose?.();
  render(app, html`
    <header class="top">
      ${brand}
      <nav>${views.map(view => html`<button>${view}</button>`)}</nav>
      <div class="actions">
        <span id="armed"></span>
        ${admin ? html`<button id="toggle"></button>` : html`<small>Viewer</small>`}
        <button id="logout">Log out</button>
      </div>
    </header>
    <div class="bar">
      <span id="connection" role="status" class="warn">Connecting…</span><span id="resources"></span>
    </div>
    <div class="banner" id="warning" role="alert" hidden>
      <span id="warning-text"></span>
      ${admin ? html`<button id="reconnect" hidden>Enter DVR login</button>` : ""}
    </div>
    <main id="page"></main>
    <div id="notice" role="status"></div>`);

  let status = initial, viewer, socket, reconnect, polling, closed = false, serial = 0;
  const notice = cameraNotice();
  function update(next) {
    if (closed) return;
    if (next.role !== initial.role || next.username !== initial.username) return login();
    status = next;
    $("armed").textContent = (next.armed ? "Armed" : "Disarmed") + (next.arm_mode === "schedule" ? " · Schedule" : "");
    $("armed").className = next.armed ? "good" : "warn";
    if (admin) $("toggle").textContent = next.armed ? "Disarm" : "Arm";
    const r = next.resources || {};
    const backend = (next.auth_failed || next.stream_error) && !next.cameras.some(c => c.online) ? "Video paused"
      : next.model_error ? "Detection unavailable"
      : next.model_ready === false ? "Starting detection…" : next.backend;
    $("resources").textContent = [
      backend, (next.detect_fps || 0) + " detection fps", (r.rss_mb || 0) + " MB",
      "CPU " + Math.round(r.cpu_percent || 0) + "%",
    ].join("  ·  ");
    const alerts = [notice(next), next.model_error,
      next.recording?.low_disk ? "Low disk space. Local recording is paused." : ""];
    if (admin) $("reconnect").hidden = !next.auth_failed || !!$("recorder-login");
    $("warning-text").textContent = alerts.filter(Boolean).join(" ");
    $("warning").hidden = !alerts.some(Boolean);
    viewer?.update?.(next);
  }
  function connection(message, healthy = false) {
    const indicator = $("connection");
    if (!indicator || closed) return;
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
      if (msg.type === "overlay") viewer?.overlay?.(msg);
      if (["alert", "clip", "delivery"].includes(msg.type)) {
        if (msg.type === "alert") toast(msg.title + " · " + msg.detail);
        viewer?.changed?.();
      }
    };
  }
  dispose = () => {
    closed = true;
    viewer?.close?.();
    clearInterval(polling);
    clearTimeout(reconnect);
    socket?.close();
  };
  async function connected(result) {
    await refresh();
    if (closed) return;
    navigate("Live");
    if (!status.auth_failed && !status.stream_error) {
      toast(result.warning || "Found " + result.channels.length + " camera(s). Starting video…");
    }
  }
  function navigate(view, selected = null) {
    if (closed) return;
    viewer?.close?.();
    viewer = null;
    document.querySelectorAll("nav button").forEach(b => b.setAttribute("aria-current", b.textContent === view ? "page" : "false"));
    const page = document.createElement("section");
    $("page").replaceChildren(page);
    window.scrollTo(0, 0);
    page.textContent = "Loading…";
    if (admin) $("reconnect").hidden = !status.auth_failed || view === "DVR login";
    const failed = err => {
      if (!page.isConnected) return;
      page.textContent = err.message;
      if (admin && status.auth_failed) $("reconnect").hidden = false;
    };
    if (admin && view === "DVR login") recorderLogin(page, connected, () => navigate("Live")).catch(failed);
    if (view === "Live") viewer = live(page, status, selected, id => navigate("Live", id), login);
    if (view === "Sightings" || view === "Alerts") {
      viewer = activity(page, status, view === "Alerts", (camera, time) => navigate("Playback", { camera, time }));
    }
    if (view === "Playback") viewer = playback(page, status, selected);
    if (view === "Health") viewer = health(page, status);
    if (admin && view === "Settings") settings(page, connected, refresh, status).catch(failed);
  }
  if (admin) $("reconnect").onclick = () => navigate("DVR login");
  document.querySelectorAll("nav button").forEach(b => { b.onclick = () => navigate(b.textContent); });
  $("logout").onclick = async () => {
    try { await post("logout"); if (!closed) login(); }
    catch (err) { toast(err.message); }
  };
  if (admin) $("toggle").onclick = async event => {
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
  update(initial);
  const hasMi = initial.cameras.some(c => c.enabled && c.source_type === "xiaomi");
  navigate(admin && initial.auth_failed && !hasMi ? "DVR login" : "Live");
  connect();
  if (result?.warning) toast(result.warning);
  polling = setInterval(refresh, 5000);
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
