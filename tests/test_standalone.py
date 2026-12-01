"""Standalone service: webhook, LLM/Muse backends, local API."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
import types

import pytest
from aiohttp.test_utils import TestClient, TestServer

from conftest import ADMIN, ALICE, BOB, GROUP_A, GROUP_B, FakeClient, base_extra, run

from line_platform.standalone import Service, claude_completion
from line_platform.store import Store

TOKEN = "local-api-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class StubModel:
    def __init__(self, answer="登船日是 2/14。"):
        self.answer = answer
        self.calls = []
        self.fail = False

    async def __call__(self, system, user, model=None):
        self.calls.append({"system": system, "user": user, "model": model})
        if self.fail:
            raise RuntimeError("boom")
        return self.answer


def make_service(tmp_path, model=None, **group_overrides):
    config = base_extra(**group_overrides)
    config["api"] = {"token": TOKEN}
    service = Service(config, store=Store(tmp_path / "data" / "line.db"), completion=model)
    service.fake = FakeClient()
    service.engine.clients = {"default": service.fake}
    for user, name, role in ((ALICE, "阿嬤", "奶奶"), (BOB, "Bob", "uncle")):
        service.engine.store.register_member("default", GROUP_A, user, local_name=name, role=role)
    return service


_n = 0


def group_event(text, user=ALICE, group=GROUP_A):
    global _n
    _n += 1
    return {
        "type": "message", "webhookEventId": f"s{_n}", "timestamp": 1_795_000_000_000 + _n * 1000,
        "source": {"type": "group", "groupId": group, "userId": user}, "replyToken": f"tok{_n}",
        "message": {"type": "text", "id": f"sm{_n}", "text": text},
    }


async def feed(service, event):
    await service.engine.handle_event(service.accounts[0], event)
    await service.engine.drain()


def sign(body: bytes, secret="test-secret") -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


# ---------------------------------------------------------------- webhook


def test_webhook_rejects_bad_signatures_and_accepts_good_ones(tmp_path):
    model = StubModel()
    service = make_service(tmp_path, model)

    async def scenario():
        async with TestClient(TestServer(service.webhook_app())) as client:
            body = json.dumps({"events": [group_event("巧可 登船日是哪天？")]}).encode()
            assert (await client.post("/webhook/line", data=body)).status == 401
            bad = await client.post("/webhook/line", data=body, headers={"X-Line-Signature": sign(body, "wrong")})
            assert bad.status == 403
            tampered = await client.post(
                "/webhook/line", data=body + b" ", headers={"X-Line-Signature": sign(body)}
            )
            assert tampered.status == 403
            assert service.engine.store.count_messages_after("default", GROUP_A, 0) == 0
            ok = await client.post("/webhook/line", data=body, headers={"X-Line-Signature": sign(body)})
            assert ok.status == 200
            await service.engine.drain()
            # LINE's "Verify" button posts an empty event list.
            empty = b'{"events":[]}'
            assert (await client.post("/webhook/line", data=empty, headers={"X-Line-Signature": sign(empty)})).status == 200
            # Nothing but the webhook and health check is exposed on this port.
            assert (await client.get("/api/v1/groups")).status == 404

    run(scenario())
    assert len(model.calls) == 1
    assert service.fake.replies[-1][1] == ["登船日是 2/14。"]
    service.engine.store.close()


# ------------------------------------------------------------ llm backend


def test_llm_backend_prompt_forbids_guessing_when_kb_lacks_answer(tmp_path):
    model = StubModel("我不知道，請問禮揚。")
    service = make_service(tmp_path, model)
    kb_path, _ = service.engine._doc_paths(service.accounts[0], service.accounts[0].groups[GROUP_A])
    kb_path.parent.mkdir(parents=True, exist_ok=True)
    kb_path.write_text("---\nkb_version: 1\n---\n登船日是 2/14。\n", encoding="utf-8")
    run(feed(service, group_event("巧可 岸上觀光多少錢？")))
    call = model.calls[0]
    assert "登船日是 2/14" in call["system"]
    assert "直接說不知道" in call["system"] and "不得編造" in call["system"] and "禮揚" in call["system"]
    assert "岸上觀光" not in call["system"]
    assert call["user"].endswith("阿嬤：巧可 岸上觀光多少錢？")
    assert call["model"] is None  # service default (Sonnet)
    assert service.fake.replies[-1][1] == ["我不知道，請問禮揚。"]
    service.engine.store.close()


def test_per_group_model_is_passed_to_the_model_call(tmp_path):
    model = StubModel()
    service = make_service(tmp_path, model)
    run(feed(service, {**group_event("/group model disney opus", user=ADMIN), "source": {"type": "user", "userId": ADMIN}}))
    run(feed(service, group_event("巧可 登船日是哪天？")))
    assert model.calls[-1]["model"] == "claude-opus-5-5"
    service.engine.store.close()


def test_llm_failure_sends_a_safe_reply(tmp_path):
    model = StubModel()
    model.fail = True
    service = make_service(tmp_path, model)
    run(feed(service, group_event("巧可 登船日是哪天？")))
    assert "沒辦法回答" in service.fake.replies[-1][1][0]
    service.engine.store.close()


def test_non_admin_dm_gets_no_model_call(tmp_path):
    model = StubModel()
    config_service = make_service(tmp_path, model)
    config_service.accounts[0].dm_policy = "open"
    event = {**group_event("登船日是哪天？"), "source": {"type": "user", "userId": ALICE}}
    run(feed(config_service, event))
    assert model.calls == []
    assert "管理指令" in config_service.fake.replies[-1][1][0]
    config_service.engine.store.close()


def test_claude_completion_request_shape():
    seen = {}

    class Messages:
        async def create(self, **kwargs):
            seen.update(kwargs)
            return types.SimpleNamespace(
                stop_reason="end_turn", content=[types.SimpleNamespace(type="text", text=" 好 ")]
            )

    client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=Messages()))
    complete = claude_completion(client=client)
    assert run(complete("SYS", "USER")) == "好"
    assert seen["model"] == "claude-sonnet-5-5"
    assert seen["system"][0]["text"] == "SYS" and seen["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert seen["messages"] == [{"role": "user", "content": "USER"}]
    run(complete("SYS", "USER", model="claude-opus-5-5"))
    assert seen["model"] == "claude-opus-5-5"


# ------------------------------------------------- muse backend + local API


def test_muse_queue_and_local_api(tmp_path):
    model = StubModel()
    service = make_service(tmp_path, model, backend="muse", muse_chat="side-1")
    store = service.engine.store

    async def scenario():
        await feed(service, group_event("訂位編號 ABX12345，10:30 大廳集合", user=BOB))
        await feed(service, group_event("巧可 登船日是哪天？"))
        assert model.calls == []  # Muse answers, not the model
        # No canned "please wait" by default; the group just gets the answer.
        assert service.fake.replies == []
        async with TestClient(TestServer(service.api_app())) as client:
            assert (await client.get("/api/v1/groups")).status == 401
            assert (await client.get("/api/v1/groups", headers={"Authorization": "Bearer nope"})).status == 401

            groups = (await (await client.get("/api/v1/groups", headers=AUTH)).json())["groups"]
            disney = next(g for g in groups if g["group"] == "disney")
            assert disney["backend"] == "muse" and disney["muse_chat"] == "side-1"
            assert any("阿嬤" in m for m in disney["members"])

            turns = (await (await client.get("/api/v1/turns", headers=AUTH)).json())["turns"]
            assert len(turns) == 1
            turn = turns[0]
            assert turn["question"] == "巧可 登船日是哪天？" and turn["sender"] == "阿嬤"
            assert turn["muse_chat"] == "side-1" and "回答規則" in turn["system_prompt"]
            other = await client.get("/api/v1/turns", params={"muse_chat": "side-2"}, headers=AUTH)
            assert (await other.json())["turns"] == []

            claim = await client.post(f"/api/v1/turns/{turn['id']}/claim", headers=AUTH)
            assert claim.status == 200
            assert (await client.post(f"/api/v1/turns/{turn['id']}/claim", headers=AUTH)).status == 409
            reply = await client.post(f"/api/v1/turns/{turn['id']}/reply", json={"text": "2/14 登船"}, headers=AUTH)
            assert (await reply.json()) == {"ok": True, "method": "reply"}  # unused reply token is still free
            assert service.fake.replies[-1][1] == ["2/14 登船"]
            again = await client.post(f"/api/v1/turns/{turn['id']}/reply", json={"text": "再一次"}, headers=AUTH)
            assert again.status == 409

            # History: redacted by default, raw on request, scoped to one group.
            msgs = (await (await client.get("/api/v1/messages", params={"group": "disney"}, headers=AUTH)).json())["messages"]
            assert [m["speaker"] for m in msgs] == ["Bob", "阿嬤", "巧可"]
            assert "ABX12345" not in msgs[0]["text"] and "10:30" in msgs[0]["text"]
            raw = await client.get("/api/v1/messages", params={"group": "disney", "redact": "0"}, headers=AUTH)
            assert "ABX12345" in (await raw.json())["messages"][0]["text"]
            hits = await client.get("/api/v1/messages", params={"group": "disney", "q": "大廳集合"}, headers=AUTH)
            assert len((await hits.json())["messages"]) == 1
            empty = await client.get("/api/v1/messages", params={"group": "other"}, headers=AUTH)
            assert (await empty.json())["messages"] == []
            assert (await client.get("/api/v1/messages", params={"group": "nope"}, headers=AUTH)).status == 404
            bad_day = await client.get("/api/v1/messages", params={"group": "disney", "day": "yesterday"}, headers=AUTH)
            assert bad_day.status == 400

            sent = await client.post("/api/v1/send", json={"group": "disney", "text": "提醒：帶護照"}, headers=AUTH)
            assert (await sent.json())["method"] == "push"
            summary = await client.get("/api/v1/summary", params={"group": "disney"}, headers=AUTH)
            assert (await summary.json())["summary"] == ""

    run(scenario())
    assert store.get_turn(1)["status"] == "answered"
    store.close()


def test_muse_answer_does_not_make_the_next_speaker_a_follow_up(tmp_path):
    """A Muse answer arrives minutes later. It belongs to whoever asked, so a
    remark from someone else who spoke in between must not wake the bot."""
    service = make_service(tmp_path, None, backend="muse", muse_chat="side-1")
    store = service.engine.store

    async def scenario():
        await feed(service, group_event("巧可 登船日是哪天？", user=ALICE))
        await feed(service, group_event("巧可 晚餐幾點？", user=BOB))
        async with TestClient(TestServer(service.api_app())) as client:
            reply = await client.post("/api/v1/turns/1/reply", json={"text": "2/14 登船"}, headers=AUTH)
            assert (await reply.json())["ok"] is True
        assert store.last_outbound("default", GROUP_A).user_id == ALICE
        # Bob's question-shaped remark right after Alice's answer stays quiet;
        # only his own explicit question (turn 2) is waiting.
        later = group_event("那 Weidi 什麼時候到", user=BOB)
        later["timestamp"] = store.last_outbound("default", GROUP_A).ts_ms + 5_000
        await feed(service, later)

    run(scenario())
    assert [t["id"] for t in store.list_turns("pending")] == [2]
    store.close()


def test_mid_sentence_auxiliary_is_not_a_question():
    from line_platform.context import is_question

    assert not is_question("@偉迪-Weidi he is designed to answer bilingually already!")
    assert not is_question("I think we can meet at 10")
    assert is_question("Is dinner at 8:15")
    assert is_question("ok. Do we need passports")
    assert is_question("what time is boarding")
    assert is_question("幾點集合")


def test_answers_quote_the_question(tmp_path):
    """Both backends quote the message they answer, and an answer still goes
    out when LINE refuses the quote."""
    service = make_service(tmp_path, StubModel(), backend="llm")
    event = group_event("巧可 登船日是哪天？")
    event["message"]["quoteToken"] = "q-llm"
    run(feed(service, event))
    assert service.fake.raw[-1]["quoteToken"] == "q-llm"
    service.engine.store.close()

    muse = make_service(tmp_path / "m", None, backend="muse", muse_chat="side-1")
    muse.fake.quote_error = 400
    asked = group_event("巧可 晚餐幾點？")
    asked["message"]["quoteToken"] = "q-muse"

    async def scenario():
        await feed(muse, asked)
        muse.engine._reply_tokens.clear()  # Muse answers after the reply token expired
        async with TestClient(TestServer(muse.api_app())) as client:
            reply = await client.post("/api/v1/turns/1/reply", json={"text": "8:15"}, headers=AUTH)
            assert (await reply.json()) == {"ok": True, "method": "push"}

    run(scenario())
    assert muse.engine.store.quote_token(muse.engine.store.get_turn(1)["seq"]) == "q-muse"
    assert muse.fake.texts_to(GROUP_A) == ["8:15"] and "quoteToken" not in muse.fake.raw[-1]
    muse.engine.store.close()


IMG = "https://pics.example.com/magnet.png"


def test_send_api_pushes_an_image_with_optional_caption(tmp_path):
    service = make_service(tmp_path, None, backend="muse", muse_chat="side-1")

    async def scenario():
        async with TestClient(TestServer(service.api_app())) as client:
            post = lambda body: client.post("/api/v1/send", json={"group": "disney", **body}, headers=AUTH)
            ok = await post({"image_url": IMG, "text": "磁鐵設計圖"})
            assert (await ok.json()) == {"ok": True, "method": "push+push"}
            assert service.fake.raw[-2] == {"type": "image", "originalContentUrl": IMG, "previewImageUrl": IMG}
            assert service.fake.raw[-1]["text"] == "磁鐵設計圖"
            only = await post({"image_url": IMG, "preview_url": "https://pics.example.com/s.jpg"})
            assert (await only.json())["method"] == "push"
            assert service.fake.raw[-1]["previewImageUrl"] == "https://pics.example.com/s.jpg"

            for bad in ({}, {"image_url": "http://pics.example.com/a.png"}, {"image_url": "/tmp/a.png"},
                        {"text": "hi", "preview_url": IMG}, {"image_url": IMG + " x"}):
                assert (await post(bad)).status == 400, bad

            msgs = (await (await client.get("/api/v1/messages", params={"group": "disney"}, headers=AUTH)).json())["messages"]
            images = [m for m in msgs if m["type"] == "image"]
            assert len(images) == 2 and images[0]["image_url"] == IMG and images[0]["direction"] == "out"

            service.fake.image_error = 400
            failed = await post({"image_url": IMG, "text": "caption"})
            assert failed.status == 502 and "400" in (await failed.json())["error"]
            assert service.fake.raw[-1]["previewImageUrl"] == "https://pics.example.com/s.jpg"  # nothing more sent

    run(scenario())
    service.engine.store.close()


def test_image_is_refused_in_shadow_groups(tmp_path):
    service = make_service(tmp_path, None, backend="muse", mode="shadow")
    outcome = run(service.engine.send_image(GROUP_A, IMG))
    assert not outcome.ok and outcome.error == "group is in shadow mode"
    assert service.fake.raw == []
    service.engine.store.close()


def test_muse_reply_can_attach_an_image(tmp_path):
    service = make_service(tmp_path, None, backend="muse", muse_chat="side-1")
    store = service.engine.store

    async def scenario():
        await feed(service, group_event("巧可 磁鐵長什麼樣子？"))
        service.engine._reply_tokens.clear()
        async with TestClient(TestServer(service.api_app())) as client:
            reply = await client.post("/api/v1/turns/1/reply", json={"image_url": IMG, "text": "這是設計圖"}, headers=AUTH)
            assert (await reply.json()) == {"ok": True, "method": "push+push"}

    run(scenario())
    turn = store.get_turn(1)
    assert turn["status"] == "answered" and turn["answer"] == "這是設計圖" and turn["answer_image"] == IMG
    assert [m["type"] for m in service.fake.raw] == ["image", "text"]
    store.close()


VID = "https://pics.example.com/tour.mp4"
AUD = "https://pics.example.com/hello.m4a"
DOC = "https://files.example.com/itinerary.pdf"


def test_send_api_pushes_video_audio_and_link_cards(tmp_path):
    service = make_service(tmp_path, None, backend="muse", muse_chat="side-1")

    async def scenario():
        async with TestClient(TestServer(service.api_app())) as client:
            post = lambda body: client.post("/api/v1/send", json={"group": "disney", **body}, headers=AUTH)
            video = await post({"video_url": VID, "preview_url": IMG, "text": "船上導覽"})
            assert (await video.json()) == {"ok": True, "method": "push+push"}
            assert service.fake.raw[-2] == {"type": "video", "originalContentUrl": VID, "previewImageUrl": IMG}
            assert service.fake.raw[-1]["text"] == "船上導覽"

            audio = await post({"audio_url": AUD, "duration_ms": 12000})
            assert (await audio.json())["method"] == "push"
            assert service.fake.raw[-1] == {"type": "audio", "originalContentUrl": AUD, "duration": 12000}

            link = await post({"link_url": DOC, "link_title": "郵輪行程表 PDF", "link_label": "下載"})
            assert (await link.json())["method"] == "push"
            card = service.fake.raw[-1]
            assert card["type"] == "flex" and card["altText"].startswith("郵輪行程表 PDF")
            assert card["contents"]["footer"]["contents"][0]["action"] == {"type": "uri", "label": "下載", "uri": DOC}

            for bad in (
                {"video_url": VID},                                   # video needs a preview image
                {"video_url": "http://pics.example.com/a.mp4", "preview_url": IMG},
                {"audio_url": AUD},                                   # audio needs its length
                {"audio_url": AUD, "duration_ms": "12s"},
                {"link_url": DOC},                                    # link needs a title
                {"link_url": "http://files.example.com/a.pdf", "link_title": "x"},
                {"link_url": DOC + "x" * 1000, "link_title": "x"},    # URI actions stop at 1000
                {"audio_url": AUD, "duration_ms": 1, "preview_url": IMG},
                {"image_url": IMG, "link_url": DOC, "link_title": "x"},  # one media per request
            ):
                assert (await post(bad)).status == 400, bad

            msgs = (await (await client.get("/api/v1/messages", params={"group": "disney"}, headers=AUTH)).json())["messages"]
            sent = [(m["type"], m.get("media_url")) for m in msgs if m["type"] in {"video", "audio", "link"}]
            assert sent == [("video", VID), ("audio", AUD), ("link", DOC)]
            assert next(m for m in msgs if m["type"] == "link")["text"] == "郵輪行程表 PDF"

    run(scenario())
    service.engine.store.close()


def test_long_link_labels_are_refused_and_dry_run_sends_nothing(tmp_path):
    service = make_service(tmp_path, None, backend="muse", muse_chat="side-1")

    async def scenario():
        await feed(service, group_event("巧可 行程表在哪？"))
        service.engine._reply_tokens.clear()
        async with TestClient(TestServer(service.api_app())) as client:
            post = lambda body: client.post("/api/v1/send", json={"group": "disney", **body}, headers=AUTH)
            long = await post({"link_url": DOC, "link_title": "文件", "link_label": "字" * 41})
            assert long.status == 400 and "link_label" in await long.text()
            dry = await post({"link_url": DOC, "link_title": "文件", "text": "說明", "dry_run": True})
            assert (await dry.json()) == {"ok": True, "dry_run": True, "would_send": ["link", "text"]}
            assert (await post({"audio_url": AUD, "dry_run": True})).status == 400  # still fully checked
            turn = await client.post(
                "/api/v1/turns/1/reply", json={"video_url": VID, "preview_url": IMG, "dry_run": True}, headers=AUTH
            )
            assert (await turn.json())["would_send"] == ["video"]

    run(scenario())
    assert service.fake.raw == [] and service.engine.store.get_turn(1)["status"] == "pending"
    assert not run(service.engine.send_link(GROUP_A, DOC, "文件", label="字" * 41)).ok
    service.engine.store.close()


def test_muse_reply_can_attach_a_link_card(tmp_path):
    service = make_service(tmp_path, None, backend="muse", muse_chat="side-1")
    store = service.engine.store

    async def scenario():
        await feed(service, group_event("巧可 行程表在哪？"))
        service.engine._reply_tokens.clear()
        async with TestClient(TestServer(service.api_app())) as client:
            reply = await client.post(
                "/api/v1/turns/1/reply", json={"link_url": DOC, "link_title": "行程表", "text": "在這裡"}, headers=AUTH
            )
            assert (await reply.json()) == {"ok": True, "method": "push+push"}

    run(scenario())
    turn = store.get_turn(1)
    assert turn["status"] == "answered" and turn["answer"] == "在這裡" and turn["answer_image"] is None
    assert json.loads(turn["answer_media"]) == {"kind": "link", "url": DOC, "title": "行程表"}
    assert [m["type"] for m in service.fake.raw] == ["flex", "text"]
    store.close()


def test_media_is_refused_in_shadow_groups(tmp_path):
    service = make_service(tmp_path, None, backend="muse", mode="shadow")
    for send in (
        service.engine.send_video(GROUP_A, VID, IMG),
        service.engine.send_audio(GROUP_A, AUD, 1000),
        service.engine.send_link(GROUP_A, DOC, "行程表"),
    ):
        outcome = run(send)
        assert not outcome.ok and outcome.error == "group is in shadow mode"
    assert service.fake.raw == []
    service.engine.store.close()


def test_stale_muse_turns_expire(tmp_path):
    service = make_service(tmp_path, None, backend="muse")
    service.turn_ttl_s = 0

    async def scenario():
        await feed(service, group_event("巧可 登船日是哪天？"))
        async with TestClient(TestServer(service.api_app())) as client:
            assert (await (await client.get("/api/v1/turns", headers=AUTH)).json())["turns"] == []

    run(scenario())
    assert service.engine.store.get_turn(1)["status"] == "expired"
    service.engine.store.close()


def test_api_cannot_send_into_shadow_group(tmp_path):
    service = make_service(tmp_path, None, mode="shadow")

    async def scenario():
        async with TestClient(TestServer(service.api_app())) as client:
            resp = await client.post("/api/v1/send", json={"group": "disney", "text": "嗨"}, headers=AUTH)
            assert resp.status == 502

    run(scenario())
    assert service.fake.pushes == []
    service.engine.store.close()


def test_seen_lists_unconfigured_chat_ids_only(tmp_path, monkeypatch, capsys):
    import yaml

    from line_platform import standalone

    monkeypatch.setenv("LINE_CONNECTOR_HOME", str(tmp_path))
    config = {"channel_access_token": "t", "channel_secret": "s", "group_policy": "allowlist"}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    service = Service(config, store=Store())
    service.engine.clients = {"default": FakeClient()}
    run(feed(service, {**group_event("我是誰"), "source": {"type": "user", "userId": ALICE}}))
    service.engine.store.close()
    monkeypatch.setattr(sys, "argv", ["line-connector", "--config", str(tmp_path / "config.yaml"), "--seen"])
    standalone.main()
    out = capsys.readouterr().out
    assert ALICE in out and "我是誰" not in out


def test_muse_binds_its_side_chat_through_the_api(tmp_path):
    service = make_service(tmp_path, None)
    uuid = "815ed4b5-2e92-4c1f-9d0a-000000000000"

    async def scenario():
        async with TestClient(TestServer(service.api_app())) as client:
            assert (await client.post("/api/v1/groups/bind", json={"group": "disney", "muse_chat": uuid})).status == 401
            bad = await client.post("/api/v1/groups/bind", json={"group": "disney", "muse_chat": ""}, headers=AUTH)
            assert bad.status == 400
            ok = await client.post("/api/v1/groups/bind", json={"group": "disney", "muse_chat": uuid}, headers=AUTH)
            # Binding does not switch who answers; that stays with the admin.
            assert (await ok.json()) == {"ok": True, "group": "disney", "backend": "llm", "muse_chat": uuid}

    run(scenario())
    key = service.engine._group_key("default", GROUP_A)
    assert uuid in service.engine.store.get_setting(key)
    service.engine.store.close()


def test_muse_ack_is_opt_in(tmp_path):
    config = base_extra(backend="muse")
    config["muse"] = {"ack_text": "收到，我查一下再回覆。"}
    service = Service(config, store=Store(tmp_path / "data" / "line.db"))
    service.fake = FakeClient()
    service.engine.clients = {"default": service.fake}
    service.engine.store.register_member("default", GROUP_A, ALICE, local_name="阿嬤", role="奶奶")
    run(feed(service, group_event("巧可 登船日是哪天？")))
    assert service.fake.replies[-1][1] == ["收到，我查一下再回覆。"]
    assert service.engine.store.get_turn(1)["status"] == "pending"
    service.engine.store.close()
