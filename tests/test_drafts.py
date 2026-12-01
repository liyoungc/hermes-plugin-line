"""Drafts: Muse writes, an admin taps 送出, the connector sends (now or later)."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from aiohttp.test_utils import TestClient, TestServer

from conftest import ADMIN, ALICE, GROUP_A, run
from test_standalone import AUTH, IMG, make_service

TPE = timezone(timedelta(hours=8))
_n = 0


def tap(service, data, user=ADMIN):
    global _n
    _n += 1
    event = {
        "type": "postback", "webhookEventId": f"pb{_n}", "timestamp": int(time.time() * 1000),
        "source": {"type": "user", "userId": user}, "replyToken": f"ptok{_n}", "postback": {"data": data},
    }
    return run(service.engine.handle_event(service.accounts[0], event))


def later(minutes):
    return (datetime.now(TPE) + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def api(service, method, path, body=None):
    async def go():
        async with TestClient(TestServer(service.api_app())) as client:
            resp = await client.request(method, path, json=body, headers=AUTH)
            return resp.status, (await resp.json() if resp.content_type == "application/json" else await resp.text())
    return run(go())


def card_data(service, index=-1):
    """The postback data of the 送出 / 取消 buttons on the latest card."""
    card = service.fake.raw[index]
    buttons = card["contents"]["footer"]["contents"]
    return [b["action"]["data"] for b in buttons]


def test_nothing_is_sent_until_the_admin_taps_send(tmp_path):
    service = make_service(tmp_path)
    status, out = api(service, "POST", "/api/v1/drafts", {"group": "disney", "text": "明早 8 點大廳集合", "note": "提醒"})
    assert status == 201 and out["draft"]["status"] == "pending" and out["draft"]["send_at"] is None
    assert service.fake.texts_to(GROUP_A) == []  # nothing in the group yet
    to, rendered = service.fake.pushes[-1]
    assert to == ADMIN and rendered[0].startswith("[card]")
    send, cancel = card_data(service)
    assert send == "draft:1:1:send" and cancel == "draft:1:1:cancel"

    tap(service, send, user=ALICE)  # not an admin: ignored
    assert service.fake.texts_to(GROUP_A) == []
    tap(service, send)
    assert service.fake.texts_to(GROUP_A) == ["明早 8 點大廳集合"]
    assert "已送到" in service.fake.replies[-1][1][0]
    tap(service, send)  # a second tap does nothing
    assert service.fake.texts_to(GROUP_A) == ["明早 8 點大廳集合"]
    assert "已經送出" in service.fake.replies[-1][1][0]
    assert api(service, "GET", "/api/v1/drafts/1")[1]["draft"]["status"] == "sent"
    service.engine.store.close()


def test_timed_draft_waits_for_its_time(tmp_path):
    service = make_service(tmp_path)
    status, out = api(service, "POST", "/api/v1/drafts",
                      {"group": "disney", "text": "出發囉", "image_url": IMG, "send_at": later(60)})
    assert status == 201
    send, _ = card_data(service)
    tap(service, send)
    assert "會在" in service.fake.replies[-1][1][0] and service.fake.texts_to(GROUP_A) == []
    assert run(service.drafts.send_due()) == []  # not yet
    due = int(time.time() * 1000) + 61 * 60 * 1000
    assert run(service.drafts.send_due(due)) == [1]
    assert service.fake.texts_to(GROUP_A) == [f"[image] {IMG}", "出發囉"]
    assert run(service.drafts.send_due(due)) == []  # sent once
    service.engine.store.close()


def test_editing_needs_a_new_tap_and_old_cards_stop_working(tmp_path):
    service = make_service(tmp_path)
    api(service, "POST", "/api/v1/drafts", {"group": "disney", "text": "v1", "send_at": later(60)})
    old_send, _ = card_data(service)
    tap(service, old_send)  # approved v1
    status, out = api(service, "PATCH", "/api/v1/drafts/1", {"text": "v2"})
    assert status == 200 and out["draft"]["status"] == "pending" and out["draft"]["version"] == 2
    new_send, _ = card_data(service)
    assert new_send == "draft:1:2:send"
    tap(service, old_send)
    assert "已失效" in service.fake.replies[-1][1][0]
    assert run(service.drafts.send_due(int(time.time() * 1000) + 61 * 60 * 1000)) == []  # v2 not approved
    tap(service, new_send)
    assert run(service.drafts.send_due(int(time.time() * 1000) + 61 * 60 * 1000)) == [1]
    assert service.fake.texts_to(GROUP_A) == ["v2"]
    service.engine.store.close()


def test_late_approval_asks_again_before_sending(tmp_path):
    service = make_service(tmp_path)
    api(service, "POST", "/api/v1/drafts", {"group": "disney", "text": "晚安", "send_at": later(5)})
    send, _ = card_data(service)
    store = service.engine.store
    store._conn.execute("UPDATE drafts SET send_at_ms=? WHERE id=1", (int(time.time() * 1000) - 10 * 60 * 1000,))
    tap(service, send)
    assert service.fake.texts_to(GROUP_A) == []
    late_card = service.fake.raw[-1]
    assert "已經過了" in late_card["altText"]
    now_button = late_card["contents"]["footer"]["contents"][0]["action"]
    assert now_button["label"] == "現在送出" and now_button["data"] == "draft:1:1:now"
    tap(service, now_button["data"])
    assert service.fake.texts_to(GROUP_A) == ["晚安"]
    store.close()


def test_cancel_from_card_or_api_and_conflicts_are_flagged(tmp_path):
    service = make_service(tmp_path)
    api(service, "POST", "/api/v1/drafts", {"group": "disney", "text": "A", "send_at": later(60)})
    _, cancel = card_data(service)
    status, out = api(service, "POST", "/api/v1/drafts", {"group": "disney", "text": "B", "send_at": later(70)})
    assert out["draft"]["near_drafts"] == [1]
    body = service.fake.raw[-1]["contents"]["body"]["contents"][1]["text"]
    assert "#1" in body  # the admin sees the clash on the card
    tap(service, cancel)
    assert "已取消" in service.fake.replies[-1][1][0]
    assert api(service, "DELETE", "/api/v1/drafts/2")[1]["draft"]["status"] == "cancelled"
    assert api(service, "DELETE", "/api/v1/drafts/2")[0] == 409
    assert run(service.drafts.send_due(int(time.time() * 1000) + 2 * 3600 * 1000)) == []
    assert service.fake.texts_to(GROUP_A) == []
    service.engine.store.close()


def test_draft_api_checks_input(tmp_path):
    service = make_service(tmp_path)
    for bad in (
        {"group": "disney", "text": "x", "send_at": "2020-01-01T09:00"},     # past
        {"group": "disney", "text": "x", "send_at": "明天早上"},              # not ISO
        {"group": "disney"},                                                  # no content
        {"group": "disney", "link_url": "https://e.com/a.pdf"},               # link without a title
    ):
        assert api(service, "POST", "/api/v1/drafts", bad)[0] == 400, bad
    assert api(service, "POST", "/api/v1/drafts", {"group": "nope", "text": "x"})[0] == 404
    status, out = api(service, "POST", "/api/v1/drafts", {"group": "disney", "text": "x", "dry_run": True})
    assert status == 200 and out["dry_run"] and service.fake.raw == []
    naive = (datetime.now(TPE) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")  # Taipei time without offset
    status, out = api(service, "POST", "/api/v1/drafts", {"group": "disney", "text": "x", "send_at": naive})
    assert status == 201 and out["draft"]["send_at"].endswith("+08:00")
    service.engine.store.close()


def test_failed_scheduled_send_tells_the_admin(tmp_path):
    service = make_service(tmp_path)
    api(service, "POST", "/api/v1/drafts", {"group": "disney", "image_url": IMG, "send_at": later(60)})
    send, _ = card_data(service)
    tap(service, send)
    service.fake.image_error = 400
    assert run(service.drafts.send_due(int(time.time() * 1000) + 61 * 60 * 1000)) == []
    assert "送出失敗" in service.fake.texts_to(ADMIN)[-1]
    assert api(service, "GET", "/api/v1/drafts/1")[1]["draft"]["status"] == "failed"
    service.engine.store.close()


def test_a_missed_time_asks_again_instead_of_sending_late(tmp_path):
    service = make_service(tmp_path)
    api(service, "POST", "/api/v1/drafts", {"group": "disney", "text": "早安", "send_at": later(60)})
    send, _ = card_data(service)
    tap(service, send)
    hours_late = int(time.time() * 1000) + 5 * 3600 * 1000  # e.g. the VPS was down
    assert run(service.drafts.send_due(hours_late)) == []
    assert service.fake.texts_to(GROUP_A) == []
    card = service.fake.raw[-1]
    assert "沒送成" in card["altText"] and card_data(service)[0] == "draft:1:1:now"
    assert run(service.drafts.send_due(hours_late)) == []  # asked once, not every tick
    assert len([p for p in service.fake.pushes if p[0] == ADMIN]) == 2
    tap(service, "draft:1:1:now")
    assert service.fake.texts_to(GROUP_A) == ["早安"]
    service.engine.store.close()
