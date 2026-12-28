import { $, html, render, api, post, onSubmit, types, toast } from "./ui.js";
import { playStream } from "./player.js";

function tile(cam) {
  return html`<div class="stage">
    <video muted autoplay playsinline aria-label="${cam.name}"></video>
    <canvas></canvas><span class="quality">Connecting</span>
  </div>
  <div class="caption"><strong>${cam.name}</strong><small></small></div>`;
}

export function live(page, status, selected, choose, expired) {
  const admin = status.role === "admin";
  const cameras = status.cameras.filter(c => c.enabled !== 0 && c.enabled !== false);
  const current = cameras.find(c => c.id === selected);
  const shown = current ? [current] : cameras;
  const signature = cams => cams.map(c => [c.id, c.channel, c.enabled, c.name].join("|")).join(",");
  render(page, current ? html`
    <div class="heading"><button id="back">← All cameras</button>
      <button id="quality">Use sub-stream</button></div>
    <div class="single">
      <article class="tile" id="cam-${current.id}">${tile(current)}</article>
      <aside class="panel">
        <h2>Zones and lines</h2>
        <div id="rules">
          ${admin ? html`<div class="row"><button id="zone">Draw zone</button><button id="line">Draw line</button></div>` : ""}
          <div id="shapes" class="stack">Loading rules…</div>
        </div>
        <div id="editor"></div>
      </aside>
    </div>` : html`
    <div class="heading"><h1>Live view</h1><span id="count"></span></div>
    <div class="grid${cameras.length >= 7 ? " compact" : ""}">${cameras.map(cam => html`
      <button class="tile" id="cam-${cam.id}">${tile(cam)}</button>`)}
    </div>
    ${!cameras.length ? "No cameras connected." : ""}`);

  const channels = new Map();
  let hd = !!current && current.source_type !== "xiaomi";
  for (const cam of shown) {
    const tile = $("cam-" + cam.id);
    if (!current) tile.onclick = () => choose(cam.id);
    const video = tile.querySelector("video"), canvas = tile.querySelector("canvas");
    const label = tile.querySelector(".quality"), caption = tile.querySelector("small");
    let overlay = cam, stop, playing = false, stale, deferred, visibility;
    let visible = true, blocked = false, closed = false;
    const rules = { zones: [], lines: [], editing: null };
    const draw = () => drawOverlay(video, canvas, playing ? overlay.tracks : [], rules);
    const observer = new ResizeObserver(draw);
    observer.observe(video);
    video.onresize = draw;
    function setQuality(message, ready) {
      if (current && ready && hd && message.startsWith("SD")) {
        hd = false;
        $("quality").textContent = "Try HD";
      }
      label.textContent = message;
      label.classList.toggle("playing", ready);
      playing = ready;
      draw();
    }
    function updateCaption(online, data) {
      const people = data.occupancy ?? 0;
      const message = blocked ? "Paused" : !online ? "Offline" : status.model_error ? "Video only"
        : people + (people === 1 ? " person" : " people") + " · " + (data.fps ?? 0) + " detection fps";
      if (caption.textContent !== message) caption.textContent = message;
      caption.classList.toggle("warn", blocked || !online);
    }
    function pause() {
      stop?.();
      stop = null;
      if (!closed) setQuality("Video paused", false);
    }
    function connectVisible() {
      if (blocked || !visible) pause();
      else if (!stop) stop = playStream(video, cam.channel, hd, setQuality, expired, cam.source_type === "xiaomi");
    }
    // Avoid keeping dozens of hardware decoders alive well below the fold.
    if (!current && shown.length > 6 && window.IntersectionObserver) {
      visible = false;
      visibility = new IntersectionObserver(([entry]) => {
        if (closed) return;
        clearTimeout(deferred);
        if (entry.isIntersecting) {
          visible = true;
          connectVisible();
        } else {
          deferred = setTimeout(() => { visible = false; pause(); }, 3000);
        }
      }, { rootMargin: "240px" });
      visibility.observe(video);
    }
    const feed = {
      update(c, isBlocked) {
        blocked = isBlocked;
        if (!c.online || blocked || !stale) overlay = c;
        updateCaption(c.online, c);
        connectVisible();
        draw();
      },
      overlay(msg) {
        if (blocked) return;
        overlay = msg;
        updateCaption(true, msg);
        clearTimeout(stale);
        stale = setTimeout(() => { stale = null; overlay = {}; draw(); }, 5000);
        draw();
      },
      close() {
        closed = true;
        clearTimeout(deferred);
        clearTimeout(stale);
        visibility?.disconnect();
        observer.disconnect();
        pause();
      },
    };
    channels.set(cam.id, feed);
    if (current) {
      $("back").onclick = () => choose(null);
      $("quality").hidden = cam.source_type === "xiaomi";
      $("quality").onclick = event => {
        hd = !hd;
        event.currentTarget.textContent = hd ? "Use sub-stream" : "Try HD";
        pause();
        connectVisible();
      };
      initEditor(cam, canvas, rules, draw, admin);
    }
  }
  function update(next) {
    if (signature(status.cameras) !== signature(next.cameras)) return choose(selected);
    status = next;
    let online = 0;

    for (const cam of next.cameras) {
      if (!channels.has(cam.id)) continue;
      const blocked = cam.stream_available === false || (cam.source_type !== "xiaomi" && next.auth_failed);
      if (cam.online && !blocked) ++online;
      channels.get(cam.id).update(cam, blocked);
    }
    if (!current) $("count").textContent = online + " of " + shown.length + " online";
  }
  update(status);
  return {
    update,
    overlay: msg => channels.get(msg.camera_id)?.overlay(msg),
    close: () => channels.forEach(feed => feed.close()),
  };
}

// Use the actual image rectangle for both hit testing and painting. Some DVRs
// supply 4:3 sub-streams and 16:9 HD, with black bars on different sides.
function viewport(video) {
  const width = video.clientWidth, height = video.clientHeight;
  const aspect = video.videoWidth / video.videoHeight || 16 / 9;
  const w = Math.min(width, height * aspect), h = w / aspect;
  return { x: (width - w) / 2, y: (height - h) / 2, w, h };
}

const pair = pt => [pt.x ?? pt[0], pt.y ?? pt[1]];
const endpoints = line => [[line.x1, line.y1], [line.x2, line.y2]];

function drawOverlay(video, canvas, tracks, rules) {
  const { x, y, w, h } = viewport(video);
  if (!w || !h) return;
  const ratio = Math.min(window.devicePixelRatio || 1, 2);
  const width = Math.round(video.clientWidth * ratio), height = Math.round(video.clientHeight * ratio);
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, width, height);
  ctx.save();
  ctx.scale(ratio, ratio);
  ctx.translate(x, y);
  ctx.font = "600 12px system-ui";
  ctx.lineWidth = 2;
  function label(text, left, top, color) {
    const size = ctx.measureText(text).width + 10;
    left = Math.max(0, Math.min(w - size, left));
    top = Math.max(0, Math.min(h - 18, top));
    ctx.fillStyle = "#06131be6";
    ctx.fillRect(left, top, size, 18);
    ctx.fillStyle = color;
    ctx.fillText(text, left + 5, top + 13, w - 10);
  }
  function path(points, color, closed = false, title = "") {
    if (!points?.length) return;
    ctx.beginPath();
    for (const [px, py] of points) ctx.lineTo(px * w, py * h);
    if (closed) {
      ctx.closePath();
      ctx.fillStyle = color + "22";
      ctx.fill();
    }
    ctx.strokeStyle = color;
    ctx.stroke();
    if (!closed && points.length === 2 && (title || points === rules.editing?.points)) {
      // The positive side of the directed segment is the forward crossing.
      const [[ax, ay], [bx, by]] = points;
      ctx.save();
      ctx.translate((ax + bx) * w / 2, (ay + by) * h / 2);
      ctx.rotate(Math.atan2((by - ay) * h, (bx - ax) * w));
      ctx.beginPath();
      ctx.moveTo(0, -10);
      ctx.lineTo(0, 14);
      ctx.moveTo(-5, 8);
      ctx.lineTo(0, 14);
      ctx.lineTo(5, 8);
      ctx.stroke();
      ctx.restore();
    }
    if (title) label(title, points[0][0] * w, points[0][1] * h, color);
  }
  const edit = rules.editing;
  for (const z of rules.zones) {
    if (edit?.source !== z && z.enabled) path(z.polygon.map(pair), "#62efd0", true, z.name);
  }
  for (const l of rules.lines) {
    if (edit?.source !== l && l.enabled) path(endpoints(l), "#9fbdff", false, l.name);
  }
  for (const t of tracks || []) {
    const [x1, y1, x2, y2] = t.box;
    path(t.trail, "#62efd0");
    ctx.strokeStyle = "#ffd470";
    ctx.strokeRect(x1 * w, y1 * h, (x2 - x1) * w, (y2 - y1) * h);
    label(t.object_type + " #" + t.track_id, x1 * w, y1 * h - 19, "#ffd470");
  }
  if (edit) {
    path(edit.points, "#ffb660", edit.zone);
    for (const [px, py] of edit.points) {
      ctx.beginPath();
      ctx.arc(px * w, py * h, 5, 0, Math.PI * 2);
      ctx.fillStyle = "#ffb660";
      ctx.fill();
      ctx.strokeStyle = "#13242b";
      ctx.stroke();
    }
  }
  ctx.restore();
}

function initEditor(cam, canvas, rules, draw, admin) {
  const list = $("shapes"), editor = $("editor"), menu = $("rules");
  let dragged = null;
  const video = canvas.previousElementSibling;
  const point = event => {
    const rect = canvas.getBoundingClientRect(), view = viewport(video);
    return [(event.clientX - rect.left - view.x) / view.w, (event.clientY - rect.top - view.y) / view.h];
  };
  canvas.onpointerdown = event => {
    const edit = rules.editing;
    if (!edit || !event.isPrimary || event.button !== 0) return;
    const [x, y] = point(event);
    const { w, h } = viewport(video);
    let index = edit.points.findIndex(([a, b]) => Math.hypot((a - x) * w, (b - y) * h) <= 12);
    if (index < 0) {
      if (x < 0 || x > 1 || y < 0 || y > 1 || (!edit.zone && edit.points.length === 2)) return;
      index = edit.points.push([x, y]) - 1;
    }
    canvas.setPointerCapture(event.pointerId);
    dragged = index;
    draw();
  };
  canvas.onpointermove = event => {
    if (!rules.editing || dragged === null || !event.isPrimary) return;
    rules.editing.points[dragged] = point(event).map(v => Math.max(0, Math.min(v, 1)));
    draw();
  };
  canvas.onlostpointercapture = () => { dragged = null; };

  async function refresh() {
    try {
      const [zones, lines] = await Promise.all([
        api("cameras/" + cam.id + "/zones"), api("cameras/" + cam.id + "/lines"),
      ]);
      if (!list.isConnected) return;
      Object.assign(rules, { zones, lines });
      list.replaceChildren();
      for (const item of [...zones, ...lines]) {
        const zone = !!item.polygon;
        const row = document.createElement("div");
        row.className = "rule";
        render(row, html`<strong>${item.name}</strong>${item.enabled ? "" : " · Off"}
          <p>${zone ? "Zone" : "Line · " + item.forward_count + " forward / " + item.reverse_count + " reverse"}
          · ${item.object_types.join(", ")}</p>
          ${admin ? html`<div class="row"><button>Edit</button><button class="danger">Delete</button></div>` : ""}`);
        list.append(row);
        if (!admin) continue;
        row.querySelector("button").onclick = () => edit(zone, item);
        row.querySelector(".danger").onclick = async () => {
          if (!confirm("Delete “" + item.name + "”?")) return;
          try {
            await api((zone ? "zones/" : "lines/") + item.id, { method: "DELETE" });
            await refresh();
          } catch (err) { toast(err.message); }
        };
      }
      if (!list.childElementCount) list.textContent = admin ? "Draw a zone to detect entry, or a line to count crossings." : "No rules configured.";
      draw();
    } catch (err) { list.textContent = err.message; }
  }
  function cancel() {
    rules.editing = null;
    canvas.classList.remove("drawing");
    editor.replaceChildren();
    menu.hidden = false;
    draw();
  }
  function edit(zone, source = {}) {
    menu.hidden = true;
    canvas.classList.add("drawing");
    const points = !source.id ? [] : zone ? source.polygon.map(pair) : endpoints(source);
    rules.editing = { zone, points, source };
    const selected = source.object_types || ["person"];
    const kind = zone ? "zone" : "line";
    render(editor, html`
      <p>Click ${zone ? "at least three corners" : "two endpoints"} on the video. Drag points to adjust.
        ${zone ? "Loitering and crowd alerts require person detection." : "The arrow shows the forward direction."}</p>
      <div class="row"><button id="undo">Undo point</button><button id="reset">Redraw</button></div>
      <form method="post" class="stack">
        <label>Name<input name="name" required maxlength="100" value="${source.name ?? (zone ? "Restricted area" : "Entrance")}"></label>
        <fieldset><legend>Detect</legend><div class="checks">
          ${types.map(t => html`<label><input type="checkbox" name="types" value="${t}" ${selected.includes(t) ? "checked" : ""}>${t}</label>`)}
        </div></fieldset>
        <div class="pair">
          <label>Active from<input type="time" name="start" value="${source.start_hour}"></label>
          <label>Until<input type="time" name="end" value="${source.end_hour}"></label>
          <label>Cooldown (s)<input type="number" name="cooldown" min="0" max="86400" step="any" required value="${source.cooldown ?? 30}"></label>
          ${zone ? html`
            <label>Min. dwell (s)<input type="number" min="0" max="86400" step="any" name="dwell" required value="${source.min_dwell ?? 0}"></label>
            <label>Loitering (s)<input type="number" min="1" max="86400" step="any" name="loiter" placeholder="Optional" value="${source.loiter_seconds}"></label>
            <label>Crowd size<input type="number" min="1" max="10000" name="crowd" placeholder="Optional" value="${source.crowd_threshold}"></label>` : ""}
        </div>
        <label><input type="checkbox" name="enabled" ${source.enabled === 0 || source.enabled === false ? "" : "checked"}>Enabled</label>
        <output role="status"></output>
        <div class="row"><button type="submit" class="primary">Save ${kind}</button><button type="button" id="cancel">Cancel</button></div>
      </form>`);
    $("cancel").onclick = cancel;
    $("undo").onclick = () => { points.pop(); draw(); };
    $("reset").onclick = () => { points.length = 0; draw(); };
    onSubmit(editor.querySelector("form"), async (_, data) => {
      const f = Object.fromEntries(data);
      if (points.length < (zone ? 3 : 2)) throw new Error(zone ? "Add at least three corners." : "Add both endpoints.");
      if (zone) {
        const area = points.reduce((sum, [x, y], i) => {
          const [a, b] = points[(i + 1) % points.length];
          return sum + x * b - a * y;
        }, 0);
        if (Math.abs(area) < 1e-8) throw new Error("Draw a zone that encloses an area.");
        if ((f.loiter || f.crowd) && !data.getAll("types").includes("person")) {
          throw new Error("Select person or clear the loitering and crowd fields.");
        }
      } else if (points[0][0] === points[1][0] && points[0][1] === points[1][1]) {
        throw new Error("Move the endpoints apart.");
      }
      if (!data.has("types")) throw new Error("Select at least one object type.");
      if (!!f.start !== !!f.end) throw new Error("Set both times or leave both blank.");
      if (!f.name.trim()) throw new Error("Enter a name.");
      await post(kind + "s", {
        id: source.id, camera_id: cam.id, name: f.name.trim(), enabled: !!f.enabled,
        object_types: data.getAll("types"), start_hour: f.start || null, end_hour: f.end || null,
        cooldown: Number(f.cooldown), ...(zone ? {
          polygon: points, min_dwell: Number(f.dwell),
          crowd_threshold: Number(f.crowd) || null, loiter_seconds: Number(f.loiter) || null,
        } : { x1: points[0][0], y1: points[0][1], x2: points[1][0], y2: points[1][1] }),
      });
      cancel();
      await refresh();
      toast("Rule saved");
    });
    draw();
  }
  if (admin) $("zone").onclick = () => edit(true);
  if (admin) $("line").onclick = () => edit(false);
  refresh();
}
