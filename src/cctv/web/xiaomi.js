import { html, render, onSubmit, post, api } from "./ui.js";

const regions = ["i2", "in", "sg", "cn", "de", "ru", "tw", "us"];
const regionNames = { i2: "i2 · India", in: "in", sg: "sg · Singapore", cn: "cn · China",
  de: "de · Europe", ru: "ru · Russia", tw: "tw · Taiwan", us: "us · United States" };
const options = (values, current) => values.map(value => value === current
  ? html`<option value="${value}" selected>${regionNames[value] || value}</option>`
  : html`<option value="${value}">${regionNames[value] || value}</option>`);
export function xiaomi(root, setup, accounts = {}, cameras = [], refresh) {
  const selected = new Map(), found = new Map();
  let challenge, started = false, region = "i2", username = "";
  const stored = () => cameras.filter(c => c.source_type === "xiaomi" && c.enabled);
  const message = text => { root.querySelector("[data-message]").textContent = text; };
  async function reload() {
    if (!setup) {
      await refresh();
      cameras = await api("cameras");
    }
    draw();
  }
  async function discover(account_id, region) {
    const devices = await post("xiaomi/devices", { account_id, region });
    for (const c of devices) found.set(c.did, c);
    draw();
    message(devices.length ? "Check each LAN address before adding a camera."
      : "No cameras found. Check the region selected in Mi Home.");
  }
  function draw() {
    const devices = new Map(found);
    for (const c of stored()) devices.set(JSON.parse(c.source_meta).did,
      { ...JSON.parse(c.source_meta), name:c.name, id:c.id, online:c.online });
    for (const c of selected.values()) devices.set(c.did, c);
    render(root, html`<h2>Xiaomi Cameras</h2>
      <p>Use your Mi Home region. Xiaomi verifies your account online. Video uses your local network.</p>
      ${Object.entries(accounts).map(([uid, region]) => html`
        <form method="post" class="stack" data-uid="${uid}">
          <strong class="good">Paired · ${uid}</strong>
          <label>Region<select name="region">${options(regions,region)}</select></label>
          <output role="status"></output>
          <div class="row"><button type="submit">Find cameras</button>
            <button type="button" data-disconnect>Disconnect account</button></div>
        </form>`)}
      <form method="post" class="stack" data-login autocomplete="off">
        ${challenge ? html`
          <small>${challenge.captcha ? "Xiaomi requests this image check to confirm a person is signing in. Enter the letters and numbers as shown." : "Enter the code Xiaomi sent you."}</small>
          ${challenge.captcha ? html`<img alt="Xiaomi verification" src="data:image/jpeg;base64,${challenge.captcha}">` : ""}
          <label>${challenge.captcha ? "Image code" : challenge.verify + " code"}
            <input name="code" required maxlength="24" autocapitalize="none" autocorrect="off" spellcheck="false"
              autocomplete="${challenge.captcha ? "off" : "one-time-code"}"></label>
          <button type="button" data-cancel>Restart sign-in</button>` : html`
          <label>Xiaomi email, phone or ID<input name="username" value="${username}" required maxlength="100" autocapitalize="none"></label>
          <label>Xiaomi password<input name="password" type="password" autocomplete="off" required maxlength="512"></label>
          <label>Mi Home region<select name="region">${options(regions,region)}</select></label>`}
        <output role="status"></output>
        <button type="submit">${challenge ? "Verify" : "Sign in to Xiaomi"}</button>
      </form>
      <small role="status" data-message></small>
      ${[...devices.values()].map(c => html`
        <form class="stack" method="post" data-device="${c.did}">
          <hr><strong>${c.name} · <span class="${c.online ? "good" : "warn"}">${c.id ? (c.online ? "Online" : "Offline") : selected.has(c.did) ? "Selected" : "Discovered"}</span></strong>
          <small>${c.model} · ID ${c.did} · ${c.region}</small>
          <label>LAN IPv4<input required name="lan_ip" value="${c.lan_ip}" placeholder="192.168.1.20" autocomplete="off"></label>
          <div class="pair">
            <label>Quality<select name="subtype">${options(["auto","hd","sd"],c.subtype)}</select></label>
            <label>Transport<select name="transport">${options(["tcp","udp"],c.transport)}</select></label>
          </div>
          <output role="status"></output>
          <div class="row"><button type="button" data-test>Test stream</button>
          <button type="submit">${c.id || selected.has(c.did) ? "Save camera" : "Add camera"}</button>
          ${c.id || selected.has(c.did) ? html`<button type="button" data-remove>Remove</button>` : ""}</div>
        </form>`)}`);
    const login = root.querySelector("[data-login]");
    function action(form, selector, fn) {
      const btn = form.querySelector(selector);
      if (!btn) return;
      btn.onclick = async () => {
        const out = form.querySelector("output");
        btn.disabled = true;
        out.textContent = "Working…";
        try { out.textContent = await fn() || ""; }
        catch (e) { out.textContent = e.message; }
        finally { btn.disabled = false; }
      };
    }
    action(login,"[data-cancel]", () => { challenge = null; draw(); });
    onSubmit(login, async (form,data) => {
      if (setup && !started) {
        if (!setup.reportValidity()) throw new Error("Create the dashboard password first.");
        await post("setup/session", {dashboard_password:setup.value});
        setup.readOnly = true;
        started = true;
      }
      const fields = Object.fromEntries(data);
      form.reset();
      if (challenge) {
        fields.challenge = challenge.challenge;
        fields.code = fields.code.trim();
      } else {
        region = fields.region;
        username = fields.username = fields.username.trim();
      }
      let result;
      try {
        result = await post("xiaomi/login", fields);
      } catch (err) {
        // A terminal error closes the private pairing process. Its image cannot be reused.
        if (!challenge || err.status === 422 || err.message.includes("operation is already")) throw err;
        challenge = null;
        draw();
        const out = root.querySelector("[data-login] output");
        out.classList.add("error");
        out.textContent = err.message;
        return;
      }
      const repeated = challenge?.captcha && result.captcha;
      challenge = result.challenge ? result : null;
      if (challenge) {
        draw();
        if (repeated) message("Xiaomi requested another image check. Use the current image.");
        return;
      }
      username = "";
      accounts[result.account_id] = result.region;
      draw();
      message("Finding cameras…");
      try { await discover(result.account_id, result.region); }
      catch (err) { message(err.message); }
    }, "Signing in…");
    for (const form of root.querySelectorAll("[data-uid]")) {
      const account_id = form.dataset.uid;
      onSubmit(form, (_, data) => discover(account_id,data.get("region")), "Finding cameras…");
      action(form,"[data-disconnect]", async () => {
        await post("xiaomi/disconnect",{account_id});
        delete accounts[account_id];
        for (const map of [found,selected]) for (const [id,c] of map) if (c.account_id === account_id) map.delete(id);
        await reload();
      });
    }
    for (const form of root.querySelectorAll("[data-device]")) {
      const {id, online, ...device} = devices.get(form.dataset.device);
      const values = () => ({...device,...Object.fromEntries(new FormData(form))});
      action(form,"[data-test]", async () => {
        if (!form.reportValidity()) return;
        await post("xiaomi/test",values());
        return "Video frame received.";
      });
      action(form,"[data-remove]", async () => {
        if (setup) selected.delete(device.did);
        else await post("xiaomi/remove",{camera_id:id});
        await reload();
      });
      onSubmit(form, async () => {
        let warning;
        if (setup) selected.set(device.did,values());
        else ({warning} = await post("xiaomi/save",values()));
        await reload();
        message(warning || (setup ? "Selected. Finish setup below." : "Camera saved. Video is starting."));
      }, "Saving…");
    }
  }
  draw();
  return () => [...selected.values()];
}
