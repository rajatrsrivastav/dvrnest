import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from cctv import db, evidence, notify


@pytest.mark.parametrize(("responses", "result"), [
    ([503, 429, 204], "delivered"), ([400], "failed"), ([500, 500, 500], "failed"),
])
def test_independent_retry_status(data_dir, monkeypatch, responses, result):
    alert = db.add_alert("zone", "test", "detail")
    calls = []
    def post(method, url, **kwargs):
        assert method == "POST" and not kwargs["trust_env"]
        if "telegram" in url:
            calls.append("telegram")
            return nullcontext(SimpleNamespace(status_code=200))
        calls.append("webhook")
        return nullcontext(SimpleNamespace(status_code=responses[calls.count("webhook") - 1]))

    monkeypatch.setattr(notify.httpx, "stream", post)
    monkeypatch.setattr(notify.Notifier, "delays", (0.01, 0.02))
    monkeypatch.setattr(notify, "desktop_notify", lambda *_: None)
    monkeypatch.setattr(notify, "load_notification_secrets", lambda: {
        "webhook_url": "https://example.invalid", "telegram_token": "fixture",
    })
    worker = notify.Notifier(lambda: dict(webhook_enabled=True, telegram_enabled=True, telegram_chat_id="1"),
                             lambda msg: None)
    try:
        worker.submit(alert, "Test", "Message", None)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            state = {d["destination"]: d for d in evidence.alert_rows()[0]["deliveries"]}
            if len(state) == 2 and all(d["status"] in {"failed", "delivered"} for d in state.values()):
                break
            time.sleep(.01)
        assert state["webhook"]["attempts"] == len(responses)
        assert state["webhook"]["status"] == result
        assert state["telegram"]["status"] == "delivered"
        assert calls.count("telegram") == 1
    finally:
        worker.stop()
    db.record_delivery(alert, "telegram", "queued", 0)
    db.init_db()
    assert evidence.alert_rows()[0]["deliveries"][0]["status"] == "interrupted"
    db.purge_older_than(time.time() + 1)
    with db.db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] == 0


def test_recipient_change_cancels_pending_retry(data_dir, monkeypatch):
    from cctv.app import _save
    from cctv.forms import SettingsBody

    alert = db.add_alert("zone", "test", "detail")
    sent = []
    sending, release, finished = (threading.Event() for _ in range(3))

    def post(method, url, **kwargs):
        assert method == "POST" and not kwargs["trust_env"]
        sent.append(url)
        sending.set()
        release.wait(3)
        return nullcontext(SimpleNamespace(status_code=503))

    def observe(message):
        if evidence.alert_rows()[0]["deliveries"][0]["status"] == "cancelled":
            finished.set()

    monkeypatch.setattr(notify.httpx, "stream", post)
    monkeypatch.setattr(notify.Notifier, "delays", (0.01,))
    monkeypatch.setattr(notify, "desktop_notify", lambda *_: None)
    first = "https://first.example.invalid"
    _save(SettingsBody(webhook_enabled=True, webhook_url=first))
    worker = notify.Notifier(lambda: db.get_json("settings", {}), observe)
    try:
        worker.submit(alert, "Test", "Message", None)
        assert sending.wait(2)
        _save(SettingsBody(webhook_url="https://second.example.invalid"))
        release.set()
        assert finished.wait(2)
        assert sent == [first]
    finally:
        release.set()
        worker.stop()


def test_capacity_and_shutdown_keep_alert_history(data_dir, monkeypatch):
    first, second, overflow = [db.add_alert("zone", "Test", "Detail") for _ in range(3)]
    started, release = threading.Event(), threading.Event()

    def post(*args, **kwargs):
        started.set()
        release.wait(3)
        return nullcontext(SimpleNamespace(status_code=204))

    monkeypatch.setattr(notify.httpx, "stream", post)
    monkeypatch.setattr(notify.Notifier, "capacity", 1)
    monkeypatch.setattr(notify, "load_notification_secrets", lambda: {"webhook_url": "https://example.invalid"})
    monkeypatch.setattr(notify, "desktop_notify", lambda *_: None)
    worker = notify.Notifier(lambda: {"webhook_enabled": True}, lambda _: None)
    try:
        worker.submit(first, "Test", "Detail", None)
        assert started.wait(2)
        worker.submit(second, "Test", "Detail", None)
        worker.submit(overflow, "Test", "Detail", None)
        with worker._condition:
            worker._closed = True
    finally:
        release.set()
        worker.stop()
    rows = {r["id"]: r["deliveries"][0]["status"] for r in evidence.alert_rows()}
    assert rows == {first: "delivered", second: "interrupted", overflow: "dropped"}


def test_other_destination_change_preserves_retry(data_dir, monkeypatch):
    from cctv.app import _save
    from cctv.forms import SettingsBody

    alert = db.add_alert("zone", "Test", "Detail")
    delivered = threading.Event()
    calls = []

    def post(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            _save(SettingsBody(telegram_chat_id="123"))
            raise notify.httpx.ReadTimeout("simulated timeout")
        delivered.set()
        return nullcontext(SimpleNamespace(status_code=200))

    monkeypatch.setattr(notify.httpx, "stream", post)
    monkeypatch.setattr(notify.Notifier, "delays", (0.01,))
    monkeypatch.setattr(notify, "desktop_notify", lambda *_: None)
    _save(SettingsBody(webhook_enabled=True, webhook_url="https://example.invalid"))
    worker = notify.Notifier(lambda: db.get_json("settings", {}), lambda _: None)
    try:
        worker.submit(alert, "Test", "Detail", None)
        assert delivered.wait(2)
    finally:
        worker.stop()
    assert len(calls) == 2
    assert evidence.alert_rows()[0]["deliveries"][0]["status"] == "delivered"
