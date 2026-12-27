import { $, api, dateTime, html, onSubmit, post, render, toast } from "./ui.js";
import { storage } from "./health.js";

export function recording(container, settings, status, refresh) {
  const cfg = settings.recording;
  function number(key, label, min, max, step = 1) {
    return html`<label>${label}<input name="${key}" type="number" min="${min}" max="${max}"
      step="${step}" value="${cfg[key]}" required></label>`;
  }
  const cameras = status.cameras.filter(c => c.enabled);
  render(container, html`<form method="post" class="columns">
    <section class="panel stack">
      <h2>Local recording</h2>
      <p>Save the shared sub-stream on this computer. Off leaves alert snapshots and short clips enabled. Event mode buffers video on disk and keeps segments around alerts.</p>
      ${cameras.map(c => html`<label class="record-mode">${c.name}
        <select data-id="${c.id}">${["off", "continuous", "event"].map(mode =>
          html`<option value="${mode}" ${mode === cfg.modes[c.id] ? "selected" : ""}>${mode === "event" ? "On alert" : mode === "off" ? "Off" : "Continuous"}</option>`)}
        </select></label>`)}
      <h2>Event buffer</h2>
      <div class="pair">${number("pre_seconds", "Before alert (s)", 0, 300)}${number("post_seconds", "After alert (s)", 0, 600)}</div>
      <p>Playback includes the full segments that overlap this window.</p>
    </section>
    <section class="panel stack">
      <h2>Storage limits</h2>
      ${storage(status.recording)}
      <p>Each mode shares one budget across all cameras. Lower limits can remove older recordings.</p>
      ${["continuous", "event"].map(mode => html`<fieldset>
        <legend>${mode === "event" ? "On alert" : "Continuous"}</legend>
        <div class="pair">${number(mode + "_days", "Keep for (days)", 1, 365)}${number(mode + "_gb", "Limit (GiB)", 0.1, 10000, 0.1)}</div>
      </fieldset>`)}
      ${number("reserve_gb", "Pause recording below free space (GiB)", 0.5, 1000, 0.1)}
      <output role="status"></output>
      <button type="submit" class="primary">Save recording settings</button>
    </section>
  </form>`);
  onSubmit(container.querySelector("form"), async (form, data) => {
    const recording = { modes: { ...cfg.modes } };
    for (const select of form.querySelectorAll("select")) recording.modes[select.dataset.id] = select.value;
    for (const [name, value] of data) recording[name] = Number(value);
    await post("settings", { recording });
    if (!form.isConnected) return;
    toast("Recording settings saved");
    await refresh();
  }, "Saving…");
}

export async function accounts(container, username) {
  render(container, html`<div class="columns">
    <div class="stack">
      <section class="panel stack"><h2>Dashboard accounts</h2><div id="users">Loading…</div></section>
      <form class="panel stack" id="new-user" method="post">
        <h2>Add account</h2>
        <p>Viewers can watch cameras and download evidence. Administrators can also change settings, read the DVR archive and manage users.</p>
        <label>Username<input required name="username" maxlength="32" pattern="[A-Za-z0-9][A-Za-z0-9_.\\-]{0,31}"
          autocomplete="off" autocapitalize="none" spellcheck="false"></label>
        <label>Password<input required name="password" type="password" minlength="8" maxlength="512" placeholder="At least 8 characters" autocomplete="new-password"></label>
        <label>Role<select name="role"><option value="viewer">Viewer</option><option value="admin">Administrator</option></select></label>
        <output role="status"></output>
        <button type="submit" class="primary">Create account</button>
      </form>
    </div>
    <section class="panel stack"><h2>Recent activity</h2><div id="audit"></div></section>
  </div>`);
  const users = $("users"), audit = $("audit");
  async function list() {
    const [items, log] = await Promise.all([api("users"), api("audit")]);
    if (!users.isConnected) return;
    render(users, html`${items.map(u => html`<div class="account">
      <div>${u.username}<small>${u.role}</small></div>
      ${["admin", username].includes(u.username) ? "" : html`<button class="danger" data-user="${u.username}">Remove</button>`}
    </div>`)}`);
    render(audit, log.length ? log.map(e => html`<div class="event"><small>${dateTime(e.created_at)} · ${e.username}</small>
      <div>${e.action}</div></div>`) : "No activity yet.");
  }
  onSubmit($("new-user"), async (form, fields) => {
    await post("users", Object.fromEntries(fields));
    form.reset();
    if (form.isConnected) { toast("Account created"); await list(); }
  }, "Creating…");
  users.onclick = async event => {
    const button = event.target.closest("button");
    if (!button || !confirm("Remove " + button.dataset.user + " and sign them out?")) return;
    button.disabled = true;
    try {
      await api("users/" + encodeURIComponent(button.dataset.user), { method: "DELETE" });
      if (users.isConnected) { toast("Account removed"); await list(); }
    } catch (err) { button.disabled = false; toast(err.message); }
  };
  await list();
}
