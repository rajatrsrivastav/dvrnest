"""Dependency-free browser logic smoke tests. Network and media are synthetic."""
import shutil
import subprocess
from pathlib import Path

import pytest


WEB = Path(__file__).resolve().parents[1] / "src" / "cctv" / "web"


@pytest.mark.skipif(not shutil.which("node"), reason="Node is optional for the dashboard")
def test_dashboard_stream_fallback_and_escaping():
    # Import as ES modules without requiring a package.json or changing Node's defaults.
    result = subprocess.run(
        ["node", "--input-type=module"],
        cwd=WEB,
        capture_output=True,
        text=True,
        timeout=15,
        input=r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const load = name => import('data:text/javascript;base64,' + readFileSync(name).toString('base64'));
const {html, render} = await load('ui.js');
const element = {};
const unsafe = '"><img src=x onerror="alert(1)">';
render(element, html`<label>${unsafe}<input value="${unsafe}"></label>${[html`<span>${unsafe}</span>`]}`);
assert.ok(element.innerHTML.includes('<span>&quot;&gt;&lt;img'));
assert.ok(!element.innerHTML.includes('<img'));

const {playStream} = await load('player.js');
async function waitForSocket(previous) {
  for (let i = 0; i < 100 && previous === socket; i++) {
    await new Promise(resolve => setTimeout(resolve, 5));
  }
  assert.notEqual(socket, previous);
}
globalThis.location = {href:'https://dashboard.test/', protocol:'https:'};
let peer, socket, objectURL, appended, offer;
class MockSource extends EventTarget {
  static isTypeSupported(codec) { return codec.includes('avc1'); }
  addSourceBuffer(mime) {
    assert.equal(mime, 'video/mp4; codecs="avc1.640029"');
    const buffer = new EventTarget();
    buffer.buffered = {length:0};
    buffer.appendBuffer = part => { appended = part; };
    return buffer;
  }
}
globalThis.window = { MediaSource: MockSource };
URL.createObjectURL = source => {
  queueMicrotask(() => source.dispatchEvent(new Event('sourceopen')));
  return objectURL = 'blob:synthetic';
};
URL.revokeObjectURL = url => { assert.equal(url, objectURL); objectURL = null; };
globalThis.WebSocket = class {
  constructor(url) { this.url = url; socket = this; }
  send(data) { this.hello = JSON.parse(data); }
  close() { this.closed = true; }
};
globalThis.RTCPeerConnection = class {
  constructor() { peer = this; this.iceGatheringState = 'complete'; }
  addTransceiver(kind, opts) { assert.equal(kind,'video'); assert.equal(opts.direction,'recvonly'); }
  createOffer() { return {sdp:'v=0'}; }
  setLocalDescription(desc) { this.localDescription = desc; }
  close() { this.closed = true; }
};
globalThis.fetch = async (path, opts) => {
  offer = {path, method:opts.method, body:opts.body};
  return {ok:false, status:502};
};
const video = Object.assign(new EventTarget(), {
  load(){}, pause(){}, play(){return Promise.resolve();}, removeAttribute(){},
});
const stop = playStream(video, 4, true, () => {}, () => assert.fail('Expired session'));
await waitForSocket();
assert.deepEqual(offer, {path:'/api/webrtc/4?hd=true', method:'POST', body:'v=0'});
assert.ok(peer.closed);
assert.equal(socket.url, 'wss://dashboard.test/api/mse/4?hd=true');
socket.onopen();
assert.equal(socket.hello.type,'mse');
assert.match(socket.hello.value,/avc1/);
assert.doesNotMatch(socket.hello.value,/hvc1/);
socket.onmessage({data:JSON.stringify({type:'mse',value:'video/mp4; codecs="avc1.640029"'})});
const segment = new ArrayBuffer(4);
socket.onmessage({data:segment});
assert.equal(appended,segment);
const hd = socket;
hd.onclose({code:1011});
await waitForSocket(hd);
assert.ok(hd.closed);
assert.equal(offer.path,'/api/webrtc/4?hd=false');
assert.equal(socket.url, 'wss://dashboard.test/api/mse/4?hd=false');
stop();
assert.ok(socket.closed);
assert.equal(objectURL,null);
""",
    )
    assert result.returncode == 0, result.stderr[-2000:]


@pytest.mark.skipif(not shutil.which("node"), reason="Node is optional for the dashboard")
def test_playback_ranges_gaps_and_local_calendar_days():
    result = subprocess.run(
        ["node", "--input-type=module"],
        cwd=WEB,
        capture_output=True,
        text=True,
        timeout=15,
        input=r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const code = readFileSync('timeline.js').toString('base64');
const t = await import('data:text/javascript;base64,' + code);
process.env.TZ = 'America/New_York';
for (const [date, hours] of [['2025-03-09',23], ['2025-11-02',25], ['2025-11-03',24]]) {
  const {start, end} = t.dayBounds(date);
  assert.equal(end - start, hours * 3600);
  assert.equal(t.localStamp(start), date + 'T00:00:00');
  assert.equal(t.localStamp(end - 1), date + 'T23:59:59');
}
const segments = [{start:-1,end:10}, {start:10,end:21.8}, {start:28,end:101}];
assert.equal(t.segmentAt(segments, 9.99), segments[0]);
assert.equal(t.segmentAt(segments, 10), segments[1]);
assert.equal(t.segmentAt(segments, 21.8), undefined);
assert.equal(t.segmentAt(segments, 27.9), undefined);
const markers = t.markers([{created_at:100, title:'tomorrow'}, {created_at:45, title:'Gate'}],
                          [{started_at:30, object_type:'dog', track_id:9}]);
assert.deepEqual(markers.map(item => item.label), ['dog #9', 'Gate', 'tomorrow']);
assert.deepEqual(t.chart(0, 100, segments, markers), {
  ranges:'M0 20H1000M1000 20H2180M2800 20H10000', alerts:'M4500 4v10', sightings:'M3000 26v10'
});
""",
    )
    assert result.returncode == 0, result.stderr[-2000:]


@pytest.mark.skipif(not shutil.which("node"), reason="Node is optional for the dashboard")
def test_camera_notice_distinguishes_offline_from_login_rejection():
    result = subprocess.run(
        ["node", "--input-type=module"], cwd=WEB, capture_output=True, text=True, timeout=10,
        input=r"""
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
const {cameraNotice} = await import("data:text/javascript;base64," + readFileSync("ui.js").toString("base64"));
const notice = cameraNotice();
const disabled = {enabled:0, online:0};
const status = {role:"admin", cameras:[{enabled:1, online:0}, disabled]};
assert.equal(notice(status, 0), "");
assert.equal(notice(status, 9999), "");
assert.match(notice(status, 10000), /same network/);
assert.doesNotMatch(notice(status, 20000), /login|password/i);
status.cameras[0].online = 1;
assert.equal(notice(status, 30000), "");
status.cameras[0].online = 0;
assert.equal(notice(status, 31000), "");
assert.equal(notice({...status,stream_error:"Video unavailable"}, 50000), "Video unavailable");
assert.match(notice({...status,auth_failed:true}, 60000), /login rejected.+Settings/);
assert.match(notice({...status,auth_failed:true,role:"viewer"}, 60000), /administrator/);
assert.equal(notice({...status,cameras:[disabled]}, 80000), "");
""",
    )
    assert result.returncode == 0, result.stderr[-1500:]


@pytest.mark.skipif(not shutil.which("node"), reason="Node is optional for the dashboard")
def test_saved_login_retry_is_explicit_and_stops_after_rejection(tmp_path):
    # Treat the copied JS files as modules even on older Node installations.
    shutil.copytree(WEB, tmp_path / "web")
    (tmp_path / "package.json").write_text('{"type":"module"}')
    result = subprocess.run(
        ["node", "--input-type=module"], cwd=tmp_path, capture_output=True, text=True, timeout=10,
        input=r"""
import assert from "node:assert/strict";
import {settings, recorderLogin} from "./web/settings.js";
const initial = {dvr_host:"127.0.0.1", dvr_rtsp_port:554, password_backend:"none", dvr_password_set:false};
const requests = [];
globalThis.fetch = async (path, options) => {
  if (path === "/api/settings") return {ok:true, json:async()=>initial};
  if (path === "/api/cameras") return {ok:true, json:async()=>[]};
  requests.push([path, JSON.parse(options.body)]);
  return {ok:false, status:401, json:async()=>({detail:"Login rejected"})};
};
const button = {}, output = {classList:{add(){}, remove(){}}};
const form = {
  elements:{dvr_username:{}, dvr_password:{}},
  querySelector: selector => selector === "output" ? output : selector === "[data-retry]" ? null : button,
};
const page = {isConnected:true,querySelectorAll:()=>[]};
const nodes = {dvr:form, settings:{}, mode:{}, performance:{}, add:{}};
globalThis.document = {getElementById:id=>nodes[id]};
const fields = {dvr_host:initial.dvr_host, dvr_rtsp_port:"554", dvr_username:"", dvr_password:""};
globalThis.FormData = class { constructor() {return Object.entries(fields)} };
await settings(page, null, null, {auth_failed:false});
assert.doesNotMatch(page.innerHTML, /name="dvr_password"[^>]*required/);
assert.match(page.innerHTML, /retry the saved login/);
assert.equal(requests.length, 0);
const submit = () => form.onsubmit({preventDefault(){}});
fields.dvr_rtsp_port = "555";
await submit();
assert.equal(requests.length, 0);
fields.dvr_rtsp_port = "554";
await submit();
assert.deepEqual(requests, [["/api/dvr",{...fields,dvr_rtsp_port:554}]]);
assert.equal(form.elements.dvr_password.required, true);
assert.equal(form.elements.dvr_username.required, true);
await settings(page, null, null, {auth_failed:true});
assert.match(page.innerHTML, /name="dvr_password"[^>]*required/);
assert.doesNotMatch(page.innerHTML, /retry the saved login/);
assert.equal(requests.length, 1);
nodes["recorder-login"] = form;
nodes["skip-dvr"] = {};
let skipped = false;
await recorderLogin(page, null, () => { skipped = true; });
assert.match(page.innerHTML, /Reconnect your DVR/);
assert.match(page.innerHTML, /name="dvr_username"[^>]*required/);
assert.match(page.innerHTML, /name="dvr_password"[^>]*required/);
assert.match(page.innerHTML, /name="dvr_host" value="127.0.0.1"/);
nodes["skip-dvr"].onclick();
assert.ok(skipped);
assert.equal(requests.length, 1);
""",
    )
    assert result.returncode == 0, result.stderr[-1500:]


@pytest.mark.skipif(not shutil.which("node"), reason="Node required")
def test_xiaomi_failed_challenge_returns_to_sign_in(tmp_path):
    shutil.copytree(WEB, tmp_path / "web")
    (tmp_path / "package.json").write_text('{"type":"module"}')
    result = subprocess.run(
        ["node", "--input-type=module"], cwd=tmp_path, capture_output=True, text=True, timeout=10,
        input=r"""
import assert from "node:assert/strict";
import {xiaomi} from "./web/xiaomi.js";
const out = {classList:{add(){}, remove(){}}}, button = {};
const form = {reset(){}, querySelector:s=>s==="output"?out:button};
// Re-render replaces the form. The old submit handler clears only its detached output.
const replacement = {classList:{add(){}}};
const root = {querySelector:s=>s==="[data-login]"?form:replacement,querySelectorAll:()=>[]};
let fields = {username:" example ",password:"synthetic",region:"sg"};
globalThis.FormData = class { constructor(){return Object.entries(fields)} };
globalThis.fetch = async (_,options) => {
  const data = JSON.parse(options.body);
  if (data.password) return {ok:true,json:async()=>({challenge:"id",captcha:"synthetic"})};
  assert.deepEqual(data,{challenge:"id",code:"aBc2"});
  return {ok:false,status:400,json:async()=>({detail:"Session ended"})};
};
xiaomi(root,null);
const submit = () => form.onsubmit({preventDefault(){}});
await submit();
assert.match(root.innerHTML,/Image code/);
fields = {code:" aBc2 "};
await submit();
assert.doesNotMatch(root.innerHTML,/Image code|synthetic/);
assert.match(root.innerHTML,/Sign in to Xiaomi/);
assert.match(root.innerHTML,/selected>sg/);
assert.equal(replacement.textContent,"Session ended");
""")
    assert result.returncode == 0, result.stderr[-1200:]
