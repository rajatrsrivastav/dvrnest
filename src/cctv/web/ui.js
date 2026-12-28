export const $ = id => document.getElementById(id);
export const types = ["person", "car", "motorcycle", "bus", "truck", "bicycle",
  "dog", "cat", "bird", "horse", "sheep", "cow"];
export const dateTime = ts => new Date(ts * 1000).toLocaleString();

// Give streams time to start. A lost network alone never implies a bad login.
export function cameraNotice() {
  let offlineSince;
  return (status, now = performance.now()) => {
    const enabled = status.cameras.filter(c => c.enabled);
    const offline = enabled.length && enabled.every(c => !c.online);
    if (!offline || status.auth_failed || status.stream_error) offlineSince = undefined;
    if (status.auth_failed) return "DVR login rejected. Automatic retries are paused. " +
      (status.role === "admin" ? "Check the device login in Settings." : "Contact your administrator.");
    if (status.stream_error) return status.role === "admin" ? status.stream_error
      : "Some video is unavailable. Contact your administrator.";
    if (!offline) return "";
    offlineSince ??= now;
    return now - offlineSince >= 10000
      ? enabled.some(c => c.source_type === "xiaomi")
        ? "All cameras are offline. Check the local network and test Xiaomi streams in Settings."
        : "All cameras are offline. Check that the dashboard computer is on the same network as the DVR and that the DVR is powered on."
      : "";
  };
}

// Escaping happens at the interpolation boundary (including quoted attribute
// values). Only a template from this module can carry nested markup.
class Markup {
  constructor(value) { this.value = value; }
}
const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
function escape(value) {
  if (Array.isArray(value)) return value.map(escape).join("");
  if (value instanceof Markup) return value.value;
  return String(value ?? "").replace(/[&<>"']/g, c => entities[c]);
}
export function html(parts, ...values) {
  return new Markup(parts.reduce((s, part, i) => s + part + escape(values[i]), ""));
}
export function render(element, content) {
  element.innerHTML = escape(content);
}
export function toast(message) {
  if (!$("notice")) return;
  const node = document.createElement("div");
  node.textContent = message;
  $("notice").replaceChildren(node);
  setTimeout(() => node.remove(), 6000);
}

export async function api(path, options = {}) {
  const res = await fetch("/api/" + path, {
    headers: { "Content-Type": "application/json" }, ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && (!["login", "setup", "dvr"].includes(path) || data.detail === "Login required")) {
    window.dispatchEvent(new Event("session-expired"));
    throw new Error("Please sign in again.");
  }
  if (!res.ok) {
    const error = new Error(typeof data.detail === "string"
      ? data.detail : "Request failed. Check your entries and try again.");
    error.status = res.status;
    throw error;
  }
  return data;
}

export const post = (path, value = {}) => api(path, {
  method: "POST", body: JSON.stringify(value),
});

// Keep a failed form editable, and never issue two simultaneous DVR probes.
export function onSubmit(form, action, pending = "") {
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('[type="submit"]') || $("finish");
    if (button.disabled) return;
    const status = form.querySelector("output");
    button.disabled = true;
    status.textContent = pending;
    status.classList.remove("error");
    try {
      await action(form, new FormData(form));
      status.textContent = "";
    } catch (err) {
      status.classList.add("error");
      status.textContent = err.message;
    } finally {
      button.disabled = false;
    }
  };
}
