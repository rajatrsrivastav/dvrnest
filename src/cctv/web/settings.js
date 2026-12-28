import { $, html, render, api, post, onSubmit, toast, types } from "./ui.js";

import { xiaomi } from "./xiaomi.js";
import { accounts, recording } from "./admin.js";

export function dvrFields(s, requireLogin = false) {
  return html`
    <div class="pair address">
      <label>DVR IPv4 address<input name="dvr_host" value="${s.dvr_host}" placeholder="Enter local IPv4 address" required autocomplete="off"></label>
      <label>RTSP port<input name="dvr_rtsp_port" type="number" min="1" max="65535" value="${s.dvr_rtsp_port ?? 554}" required></label>
    </div>
    <label>DVR username<input name="dvr_username" ${requireLogin ? "required" : ""} maxlength="100"
      placeholder="${requireLogin ? "Enter device username" : "Leave blank to use saved username"}"
      autocapitalize="none" spellcheck="false" autocomplete="off"></label>
    <label>DVR password<input type="password" name="dvr_password" maxlength="512" autocomplete="off"
      placeholder="${requireLogin ? "Enter device password" : "Leave blank to use saved password"}" ${requireLogin ? "required" : ""}></label>
  `;
}

export async function recorderLogin(page, connected, skip) {
  const saved = await api("settings");
  if (!page.isConnected) return;
  render(page, html`<section class="gate recovery">
    <form method="post" class="panel stack" id="recorder-login" autocomplete="off">
      <h1>Reconnect your DVR</h1>
      <p>Confirm the address and use the device account with permission to view live cameras. Your iCMOB and DVRNest accounts may have different passwords.</p>
      ${dvrFields(saved, true)}
      <p>Only submit a verified login. Changing the address or port turns local recording off.</p>
      <output role="status"></output>
      <button type="submit" class="primary">Connect DVR</button>
      <button type="button" id="skip-dvr">Continue without live video</button>
    </form>
  </section>`);
  connectDvr($("recorder-login"), saved, connected);
  $("skip-dvr").onclick = skip;
}

export function connectDvr(form, initial, connected, devices) {
  onSubmit(form, async (form, data) => {
    const fields = Object.fromEntries(data);
    const selected = devices?.();
    if (selected) {
      if (!selected.length) throw new Error("Add a Xiaomi camera before finishing setup.");
      fields.xiaomi = selected;
    }
    if (fields.dvr_host !== undefined) {
      fields.dvr_host = fields.dvr_host.trim();
      fields.dvr_rtsp_port = Number(fields.dvr_rtsp_port);
    }
    if (fields.dvr_username && !fields.dvr_username.trim()) {
      throw new Error("Enter a valid DVR username.");
    }
    if (initial) {
      const moved = fields.dvr_host !== initial.dvr_host || fields.dvr_rtsp_port !== initial.dvr_rtsp_port;
      if (moved && (!fields.dvr_username || !fields.dvr_password)) {
        throw new Error("Enter both device credentials when changing the address or port.");
      }
      if (fields.dvr_username && !fields.dvr_password) {
        throw new Error("Enter the device password for this username.");
      }
    }
    form.elements.dvr_password.value = "";
    let result;
    try {
      result = await post(initial ? "dvr" : "setup", fields);
    } catch (error) {
      if (error.status === 401) {
        form.querySelector("[data-retry]")?.remove();
        const username = form.elements.dvr_username;
        username.required = true;
        username.placeholder = "Enter device username";
        form.elements.dvr_password.required = true;
        form.elements.dvr_password.placeholder = "Re-enter device password";
      }
      throw error;
    }
    if (form.isConnected) await connected(result);
  }, initial ? "Checking the DVR and looking for cameras…" : "Connecting cameras…");
}

function addWindow(window = { start: "22:00", end: "06:00" }) {
  const row = document.createElement("fieldset");
  row.className = "window";
  render(row, html`<div class="checks">
    ${["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((day, i) =>
      html`<label><input type="checkbox" value="${i}" ${!window.days?.length || window.days.includes(i) ? "checked" : ""}>${day}</label>`)}
    </div>
    <div class="pair">
      <label>Start<input type="time" value="${window.start}" required></label>
      <label>End<input type="time" value="${window.end}" required></label>
    </div>
    <button type="button" class="danger">Remove window</button>`);
  row.querySelector("button").onclick = () => row.remove();
  $("windows").append(row);
}

function readWindow(row) {
  const days = [...row.querySelectorAll("input:checked")].map(box => Number(box.value));
  const [start, end] = [...row.querySelectorAll('[type="time"]')].map(input => input.value);
  if (!days.length) throw new Error("Choose at least one day for each window.");
  if (start === end) throw new Error("Use different start and end times.");
  return { start, end, days };
}

export async function settings(page, connected, refresh, status) {
  const [s, cameras] = await Promise.all([api("settings"), api("cameras")]);
  if (!page.isConnected) return;
  render(page, html`
    <div class="heading"><h1>Settings</h1></div>
    <div class="row panes">
      <button aria-pressed="true" data-pane="monitoring">Monitoring</button>
      <button aria-pressed="false" data-pane="recording">Recording</button>
      <button aria-pressed="false" data-pane="mi">Xiaomi Cameras</button>
      <button aria-pressed="false" data-pane="accounts">Accounts</button>
    </div>
    <div id="recording" hidden></div>
    <section id="mi" class="panel stack mi" hidden></section>
    <div id="accounts" hidden></div>
    <div class="columns" id="monitoring">
      <form method="post" class="stack" id="settings">
        <section class="panel stack">
          <h2>Detection and alert evidence</h2>
          <label>Performance
            <select id="performance">
              <option value="balanced">Balanced · Lower resource use</option>
              <option value="maximum">Maximum · More processing</option>
            </select>
          </label>
          <div class="pair">
            <label>Keep for (days)<input id="days" type="number" min="1" max="365" required value="${s.retention_days}"></label>
            <label>Media limit (GiB)<input id="gb" type="number" min="0.1" step="0.1" max="1000" required value="${s.retention_gb}"></label>
          </div>
          <p>These limits apply to snapshots and short clips. Manage full recordings under Recording.</p>
        </section>
        <section class="panel stack">
          <h2>Detection filters</h2>
          <p>Check objects to ignore on each camera. This stops new overlays, sightings, counts and rule alerts for those objects. Existing history stays available.</p>
          ${cameras.filter(cam => cam.enabled).map(cam => html`
            <details data-camera="${cam.id}">
              <summary>${cam.name} · <span>${s.excluded_types?.[cam.id]?.length || 0}</span> ignored</summary>
              <div class="checks">
                ${types.map(type => html`<label><input type="checkbox" value="${type}"
                  ${s.excluded_types?.[cam.id]?.includes(type) ? "checked" : ""}>${type}</label>`)}
              </div>
            </details>`)}
        </section>
        <section class="panel stack">
          <h2>Alert schedule</h2>
          <label>Arm mode
            <select id="mode">
              <option value="armed">Always armed</option>
              <option value="disarmed">Disarmed</option>
              <option value="schedule">Follow schedule</option>
            </select>
          </label>
          <details id="schedule">
            <summary>Schedule windows</summary>
            <p>Choose the days each window starts. Times use the dashboard computer’s clock.</p>
            <div class="stack" id="windows"></div>
            <button id="add" type="button">Add window</button>
          </details>
        </section>
        <section class="panel stack">
          <h2>Notifications</h2>
          <p>Enabling a destination sends alert details and available snapshots outside this dashboard. Leave saved secrets blank to keep them.</p>
          <label><input id="webhook-on" type="checkbox" ${s.webhook_enabled ? "checked" : ""}>Enable webhook</label>
          <label>HTTPS webhook URL<input id="webhook" type="password" autocomplete="off" placeholder="${s.webhook_configured ? "Saved" : "https://…"}"></label>
          <label><input id="telegram-on" type="checkbox" ${s.telegram_enabled ? "checked" : ""}>Enable Telegram</label>
          <div class="pair">
            <label>Bot token<input id="token" type="password" autocomplete="off" placeholder="${s.telegram_configured ? "Saved" : ""}"></label>
            <label>Chat ID<input id="chat" autocomplete="off" value="${s.telegram_chat_id}"></label>
          </div>
        </section>
        <output role="status"></output>
        <button class="primary" type="submit">Save settings</button>
      </form>
      <form method="post" class="panel stack" id="dvr" autocomplete="off">
        <h2>DVR connection</h2>
        <p>A rescan pauses video. After a rejection, confirm both device credentials before reconnecting.</p>
        <p>Changing the DVR address or port turns off local recording for DVR channels. Review the Recording tab after connecting.</p>
        ${s.dvr_host && !status.auth_failed ? html`<p data-retry>To retry the saved login, leave both login fields blank and choose Save DVR and rescan.</p>` : ""}
        ${dvrFields(s, status.auth_failed || !s.dvr_host)}
        <p>Password storage · ${s.password_backend === "none" ? "Unavailable" : s.password_backend}</p>
        <output role="status"></output>
        <button type="submit">Save DVR and rescan</button>
      </form>
    </div>`);
  const tabs = page.querySelectorAll("[data-pane]");
  for (const tab of tabs) tab.onclick = () => {
    for (const link of tabs) {
      link.setAttribute("aria-pressed", link === tab ? "true" : "false");
      $(link.dataset.pane).hidden = link !== tab;
    }
    if (tab.dataset.pane === "recording" && !$("recording").childElementCount) {
      recording($("recording"), s, status, refresh);
    }
    if (tab.dataset.pane === "mi" && !$("mi").childElementCount) {
      if (location.hostname.endsWith(".ts.net")) $("mi").textContent = "Manage Xiaomi cameras on the dashboard computer.";
      else xiaomi($("mi"), null, s.xiaomi_accounts, cameras, refresh);
    }
    if (tab.dataset.pane === "accounts") {
      const pane = $("accounts");
      accounts(pane, status.username).catch(err => { pane.textContent = err.message; });
    }
  };
  $("performance").value = s.performance;
  $("mode").value = s.arm_mode;
  for (const window of s.arm_schedule || []) addWindow(window);
  $("add").onclick = () => addWindow();
  $("mode").onchange = () => {
    if ($("mode").value !== "schedule") return;
    $("schedule").open = true;
    if (!$("windows").childElementCount) addWindow();
  };
  $("mode").onchange();
  const filters = page.querySelectorAll("details[data-camera]");
  for (const row of filters) {
    row.onchange = () => { row.querySelector("span").textContent = row.querySelectorAll("input:checked").length; };
  }
  connectDvr($("dvr"), s, connected);
  onSubmit($("settings"), async form => {
    const excluded_types = { ...s.excluded_types };
    for (const row of filters) {
      const selected = [...row.querySelectorAll("input:checked")].map(box => box.value);
      if (selected.length) excluded_types[row.dataset.camera] = selected;
      else delete excluded_types[row.dataset.camera];
    }
    const payload = {
      excluded_types,
      performance: $("performance").value,
      retention_days: Number($("days").value),
      retention_gb: Number($("gb").value),
      arm_mode: $("mode").value,
      arm_schedule: [...$("windows").children].map(readWindow),
      webhook_enabled: $("webhook-on").checked,
      telegram_chat_id: $("chat").value.trim(),
      telegram_enabled: $("telegram-on").checked,
    };
    if (payload.arm_mode === "schedule" && !payload.arm_schedule.length) throw new Error("Add a schedule window first.");
    if ($("webhook").value.trim()) payload.webhook_url = $("webhook").value.trim();
    if ($("token").value.trim()) payload.telegram_token = $("token").value.trim();
    const saved = await post("settings", payload);
    if (!form.isConnected) return;
    $("webhook").value = $("token").value = "";
    $("webhook").placeholder = saved.webhook_configured ? "Saved" : "https://…";
    $("token").placeholder = saved.telegram_configured ? "Saved" : "";
    toast("Settings saved");
    await refresh();
  }, "Saving…");
}
