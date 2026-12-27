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
