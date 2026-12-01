"""Standalone LINE connector service (no Hermes required).

Two listeners:

* the **webhook** port (default 18791) — the only thing the public tunnel
  points at. It accepts signed LINE webhooks and nothing else.
* the **local API** port (default 18792, bound to 127.0.0.1, bearer token)
  — how another agent on the same machine (Muse) reads LINE history,
  fetches questions waiting for it, and sends replies.

Who answers a triggered question is chosen per group: ``llm`` (this
service calls Claude directly) or ``muse`` (the turn is queued for the
external agent). Admins switch it at runtime by DM:
``/group backend <label> llm|muse``.

Run:  ``python -m line_platform.standalone --config /path/to/config.yaml``
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import signal
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import aiohttp
from aiohttp import web

from .client import LINE_SIGNATURE_HEADER, LineApiError, verify_signature
from .config import DEFAULT_PORT, LineAccount, accounts_from_extra
from .context import Speakers, redact
from .drafts import DraftDesk
from .engine import LINK_LABEL_MAX, LINK_URL_MAX, Engine, Turn, media_url_problem
from .store import EventRow, Store, default_data_dir

logger = logging.getLogger("line_platform.standalone")

DEFAULT_API_PORT = 18792
DEFAULT_MODEL = "claude-sonnet-5-5"
FAILURE_REPLY = "我現在沒辦法回答這個問題，請稍後再試，或直接問{owner}。"
DM_REPLY = "私訊目前只提供管理指令。輸入 /help 查看。"

# (system_prompt, user_prompt, model=None) -> text
Completion = Callable[..., Awaitable[str]]


class BackendError(RuntimeError):
    pass


def claude_completion(model: str = DEFAULT_MODEL, effort: str = "low", client: Any = None) -> Completion:
    """Single Messages API call per question. The stable part of the context
    (rules, pinned facts, knowledge base, summary) is the cached system
    prompt; the per-message part goes in the user turn."""
    if client is None:
        import anthropic

        client = anthropic.AsyncAnthropic()

    default_model = model

    async def complete(system_prompt: str, user_prompt: str, model: Optional[str] = None) -> str:
        response = await client.beta.messages.create(
            model=model or default_model,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": effort},
            system=[{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user_prompt}],
        )
        if response.stop_reason == "refusal":
            raise BackendError("model declined the request")
        text = "".join(block.text for block in response.content if block.type == "text").strip()
        if not text:
            raise BackendError(f"empty model response (stop_reason={response.stop_reason})")
        return text

    return complete


def user_prompt_for(turn: Turn) -> str:
    volatile = turn.context.volatile if turn.context else ""
    return f"{volatile}\n\n[提問]\n{turn.sender_name or '成員'}：{turn.text}".strip()


def _resolve_env(value: Any) -> str:
    text = str(value or "").strip()
    if text.startswith("env:"):
        return os.getenv(text[4:].strip(), "").strip()
    return text


MEDIA_FIELDS = ("image_url", "video_url", "audio_url", "link_url")


def _message_fields(body: Any) -> tuple[str, Optional[dict[str, Any]]]:
    """text plus at most one media spec (image / video / audio / link) from
    an API body; 400 when unusable. With media, the text is sent after it."""
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="JSON object required")

    def field(name: str) -> Optional[str]:
        return str(body.get(name) or "").strip() or None

    text = field("text") or ""
    given = [name for name in MEDIA_FIELDS if field(name)]
    if not text and not given:
        raise web.HTTPBadRequest(text="text or image_url/video_url/audio_url/link_url is required")
    if len(given) > 1:
        raise web.HTTPBadRequest(text=f"send one of {', '.join(given)} per request")
    preview_url = field("preview_url")
    if preview_url and (not given or given[0] not in {"image_url", "video_url"}):
        raise web.HTTPBadRequest(text="preview_url needs image_url or video_url")
    if not given:
        return text, None
    name = given[0]
    url = field(name)
    limit = LINK_URL_MAX if name == "link_url" else 2000
    problem = media_url_problem(url, name, limit) or (
        media_url_problem(preview_url, "preview_url") if preview_url else None
    )
    if problem:
        raise web.HTTPBadRequest(text=problem)
    kind = name[: -len("_url")]
    media: dict[str, Any] = {"kind": kind, "url": url}
    if kind in {"image", "video"} and preview_url:
        media["preview_url"] = preview_url
    if kind == "video" and not preview_url:
        raise web.HTTPBadRequest(text="video_url needs preview_url (a https JPEG/PNG shown before playing)")
    if kind == "audio":
        duration = body.get("duration_ms")
        if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
            raise web.HTTPBadRequest(text="audio_url needs duration_ms (a positive whole number)")
        media["duration_ms"] = duration
    if kind == "link":
        title = field("link_title")
        if not title:
            raise web.HTTPBadRequest(text="link_url needs link_title")
        media["title"] = title
        label = field("link_label")
        if label:
            if len(label) > LINK_LABEL_MAX:
                raise web.HTTPBadRequest(text=f"link_label must be at most {LINK_LABEL_MAX} characters")
            media["label"] = label
    return text, media


def _parse_send_at(value: Any, account: LineAccount) -> Optional[int]:
    """ISO 8601 time (local to the account when it has no offset) -> epoch ms; None sends on approval."""
    if value in (None, ""):
        return None
    try:
        when = datetime.fromisoformat(str(value).strip())
    except ValueError:
        raise web.HTTPBadRequest(text="send_at must be an ISO 8601 time, e.g. 2026-12-05T09:00+08:00")
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone(timedelta(hours=account.utc_offset_hours)))
    ms = int(when.timestamp() * 1000)
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    if ms <= now:
        raise web.HTTPBadRequest(text="send_at is in the past")
    if ms > now + 366 * 24 * 3600 * 1000:
        raise web.HTTPBadRequest(text="send_at is more than a year away")
    return ms


def _dry_run(body: Any, text: str, media: Optional[dict[str, Any]]) -> Optional[web.Response]:
    """With ``"dry_run": true`` the request is fully checked but nothing is sent."""
    if body.get("dry_run") is not True:
        return None
    would = ([media["kind"]] if media else []) + (["text"] if text else [])
    return web.json_response({"ok": True, "dry_run": True, "would_send": would})


_SENT_MEDIA = {"image", "video", "audio", "link"}


class Service:
    def __init__(
        self,
        config: dict[str, Any],
        *,
        store: Optional[Store] = None,
        completion: Optional[Completion] = None,
    ):
        self.config = config
        self.host = str(config.get("host") or "127.0.0.1")
        self.port = int(config.get("port") or DEFAULT_PORT)
        api = config.get("api") or {}
        self.api_host = str(api.get("host") or "127.0.0.1")
        self.api_port = int(api.get("port") or DEFAULT_API_PORT)
        self.api_token = _resolve_env(api.get("token"))
        muse = config.get("muse") or {}
        self.muse_notify_url = _resolve_env(muse.get("notify_url"))
        self.muse_notify_token = _resolve_env(muse.get("notify_token"))
        self.turn_ttl_s = int(muse.get("turn_ttl_s") or 900)
        # Optional placeholder sent while Muse works. Off by default: the
        # group found a canned "please wait" noisy, and LINE offers bots no
        # reaction or group typing indicator to use instead.
        self.muse_ack_text = str(muse.get("ack_text") or "").strip()
        self.owner_label = str(config.get("owner_label") or "禮揚")
        self.accounts: list[LineAccount] = accounts_from_extra(config)
        self.completion = completion
        self.engine = Engine(
            self.accounts, dispatch=self.dispatch, store=store, summarizer=completion,
            media_saver=self._save_media, owner_label=self.owner_label,
        )
        self._session: Optional[aiohttp.ClientSession] = None
        self._runners: list[web.AppRunner] = []
        self.drafts = DraftDesk(self.engine)
        self.engine.postback_handler = self.drafts.on_postback
        self.draft_tick_s = float((config.get("drafts") or {}).get("tick_s") or 20)
        self._ticker: Optional[asyncio.Task] = None

    # -- answering ----------------------------------------------------------

    def _save_media(self, data: bytes, msg_type: str) -> str:
        media_dir = self.engine.store.path.parent / "media"
        media_dir.mkdir(mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(suffix=".jpg" if msg_type == "image" else ".m4a", dir=media_dir)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return path

    async def dispatch(self, turn: Turn) -> None:
        aid = turn.account.account_id
        if turn.group is None or turn.context is None:
            if turn.chat_type == "dm":
                await self.engine.send_text(turn.chat_id, DM_REPLY, account_id=aid)
            return
        backend = self.engine.group_backend(turn.account, turn.group)
        if backend == "muse":
            await self._queue_for_muse(turn)
            return
        if self.completion is None:
            logger.error("[line_platform] group %s uses backend llm but no model is configured", turn.group.name)
            return
        try:
            answer = await self.completion(turn.context.stable, user_prompt_for(turn), model=turn.group.model)
        except Exception as exc:
            logger.error("[line_platform] llm backend failed group=%s: %s", turn.group.name, exc)
            answer = FAILURE_REPLY.format(owner=self.owner_label)
        await self.engine.send_text(
            turn.chat_id, answer, account_id=aid, quote_token=self.engine.store.quote_token(turn.seq)
        )

    async def _queue_for_muse(self, turn: Turn) -> None:
        assert turn.group is not None and turn.context is not None
        turn_id = self.engine.store.enqueue_turn(
            account_id=turn.account.account_id, group_id=turn.group.group_id, user_id=turn.user_id,
            seq=turn.seq, sender=turn.sender_name, question=turn.text,
            system_prompt=turn.context.stable, context=turn.context.volatile,
        )
        logger.info("[line_platform] queued turn %d for muse group=%s", turn_id, turn.group.name)
        if self.muse_ack_text:
            await self.engine.send_text(turn.chat_id, self.muse_ack_text, account_id=turn.account.account_id)
        if not self.muse_notify_url or self._session is None:
            return
        headers = {"Authorization": f"Bearer {self.muse_notify_token}"} if self.muse_notify_token else {}
        try:
            async with self._session.post(
                self.muse_notify_url, json={"turn_id": turn_id, "group": turn.group.name, "muse_chat": turn.group.muse_chat or ""}, headers=headers,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 300:
                    logger.warning("[line_platform] muse notify returned %s", resp.status)
        except Exception as exc:
            # The turn stays queued; a poller still picks it up.
            logger.warning("[line_platform] muse notify failed: %s", exc.__class__.__name__)

    # -- webhook ------------------------------------------------------------

    def _webhook_handler(self, account: LineAccount):
        async def handler(request: web.Request) -> web.Response:
            raw_body = await request.read()
            signature = request.headers.get(LINE_SIGNATURE_HEADER)
            if not signature:
                return web.Response(status=401, text="missing signature")
            if not verify_signature(raw_body, signature, account.channel_secret):
                logger.warning("[line_platform] invalid signature account=%s", account.account_id)
                return web.Response(status=403, text="invalid signature")
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return web.Response(status=400, text="invalid json")
            for event in payload.get("events") or []:
                if isinstance(event, dict):
                    self.engine._spawn(self.engine.handle_event(account, event))
            return web.Response(text="ok")

        return handler

    def webhook_app(self) -> web.Application:
        app = web.Application(client_max_size=2 * 1024 * 1024)
        async def health(_request: web.Request) -> web.Response:
            return web.Response(text="ok")

        app.router.add_get("/health", health)
        for account in self.accounts:
            app.router.add_post(account.webhook_path, self._webhook_handler(account))
        return app

    # -- local API ------------------------------------------------------------

    def _authorized(self, request: web.Request) -> bool:
        header = request.headers.get("Authorization", "")
        return bool(self.api_token) and hmac.compare_digest(header, f"Bearer {self.api_token}")

    def _account(self, request: web.Request, body: Optional[dict[str, Any]] = None) -> LineAccount:
        key = (body or {}).get("account") or request.query.get("account")
        if key:
            if key not in self.engine.accounts:
                raise web.HTTPNotFound(text="unknown account")
            return self.engine.accounts[key]
        if len(self.engine.accounts) != 1:
            raise web.HTTPBadRequest(text="account is required")
        return next(iter(self.engine.accounts.values()))

    def _group(self, account: LineAccount, key: Any):
        group = account.find_group(str(key or ""))
        if group is None:
            raise web.HTTPNotFound(text="unknown group")
        return group

    def _rows_json(self, account: LineAccount, group, rows: list[EventRow], redacted: bool) -> list[dict[str, Any]]:
        speakers = Speakers(
            self.engine.store, account.account_id, group.group_id, group.bot_names[0] if group.bot_names else "bot"
        )
        tz = timezone(timedelta(hours=account.utc_offset_hours))
        return [
            {
                "seq": row.seq,
                "time": datetime.fromtimestamp(row.ts_ms / 1000, tz).isoformat(timespec="seconds"),
                "speaker": speakers.name(row),
                "direction": row.direction,
                "type": row.msg_type,
                "text": redact(row.text) if redacted else row.text,
                # Only media the bot sent carry a URL; inbound media_ref is a local path.
                **({"media_url": row.media_ref} if row.direction == "out" and row.msg_type in _SENT_MEDIA else {}),
                **({"image_url": row.media_ref} if row.direction == "out" and row.msg_type == "image" else {}),
            }
            for row in rows
        ]

    def api_app(self) -> web.Application:
        store = self.engine.store

        @web.middleware
        async def auth(request: web.Request, handler):
            if not self._authorized(request):
                return web.json_response({"error": "unauthorized"}, status=401)
            return await handler(request)

        async def groups(request: web.Request) -> web.Response:
            out = []
            for account in self.engine.accounts.values():
                for group in account.groups.values():
                    out.append({
                        "account": account.account_id, "group": group.name, "mode": group.mode,
                        "backend": group.backend, "model": group.model or "", "muse_chat": group.muse_chat or "",
                        "members": [m.card() for m in store.group_members(account.account_id, group.group_id)],
                    })
            return web.json_response({"groups": out})

        async def bind(request: web.Request) -> web.Response:
            """Muse registers the side chat a group belongs to. This only
            records the binding; switching the group to the muse backend
            stays an admin decision (``/group backend``)."""
            body = await request.json()
            account = self._account(request, body)
            group = self._group(account, body.get("group"))
            chat = str(body.get("muse_chat") or "").strip()
            if not chat or len(chat) > 200 or any(c.isspace() for c in chat):
                raise web.HTTPBadRequest(text="muse_chat is required")
            self.engine._save_group_override(account, group, muse_chat=chat)
            logger.info("[line_platform] group=%s bound to a muse side chat via API", group.name)
            return web.json_response({"ok": True, "group": group.name, "backend": group.backend, "muse_chat": chat})

        async def messages(request: web.Request) -> web.Response:
            account = self._account(request)
            group = self._group(account, request.query.get("group"))
            redacted = request.query.get("redact", "1") != "0"
            limit = max(1, min(int(request.query.get("limit", "200")), 1000))
            aid, gid = account.account_id, group.group_id
            if request.query.get("day"):
                try:
                    rows = store.messages_on(aid, gid, request.query["day"], utc_offset_hours=account.utc_offset_hours)
                except ValueError:
                    raise web.HTTPBadRequest(text="day must be YYYY-MM-DD")
            elif request.query.get("q"):
                rows = store.search(aid, gid, request.query["q"].split(), limit=min(limit, 100))
            elif request.query.get("after_seq"):
                rows = store.messages_after(aid, gid, int(request.query["after_seq"]), limit=limit)
            else:
                rows = store.recent_messages(aid, gid, limit=limit)
            return web.json_response({"group": group.name, "messages": self._rows_json(account, group, rows, redacted)})

        async def summary(request: web.Request) -> web.Response:
            account = self._account(request)
            group = self._group(account, request.query.get("group"))
            current = store.get_summary(account.account_id, group.group_id)
            return web.json_response({"group": group.name, "summary": current["summary"] if current else ""})

        def turn_json(row: dict[str, Any]) -> dict[str, Any]:
            account = self.engine.accounts.get(row["account_id"])
            group = account.group(row["group_id"]) if account else None
            return {
                "id": row["id"], "account": row["account_id"], "group": group.name if group else "",
                "muse_chat": (group.muse_chat or "") if group else "",
                "status": row["status"], "sender": row["sender"], "question": row["question"],
                "system_prompt": row["system_prompt"], "context": row["context"],
                "age_s": max(0, int((datetime.now().timestamp() * 1000 - row["created_ms"]) / 1000)),
            }

        async def turns(request: web.Request) -> web.Response:
            store.expire_turns(self.turn_ttl_s * 1000)
            out = [turn_json(r) for r in store.list_turns(request.query.get("status", "pending"))]
            chat = request.query.get("muse_chat")
            if chat:
                out = [t for t in out if t["muse_chat"] == chat]
            return web.json_response({"turns": out})

        async def claim(request: web.Request) -> web.Response:
            turn_id = int(request.match_info["turn_id"])
            if not store.claim_turn(turn_id):
                return web.json_response({"error": "not pending"}, status=409)
            return web.json_response({"turn": turn_json(store.get_turn(turn_id))})

        async def reply(request: web.Request) -> web.Response:
            turn_id = int(request.match_info["turn_id"])
            body = await request.json()
            text, media = _message_fields(body)
            row = store.get_turn(turn_id)
            if row is None:
                raise web.HTTPNotFound(text="unknown turn")
            if row["status"] not in {"pending", "claimed"}:
                return web.json_response({"error": f"turn is {row['status']}"}, status=409)
            dry = _dry_run(body, text, media)
            if dry is not None:
                return dry
            methods = []
            if media:
                outcome = await self.engine.send_media(
                    row["group_id"], media, account_id=row["account_id"], answering=row.get("user_id"),
                )
                if not outcome.ok:
                    return web.json_response({"error": outcome.error}, status=502)
                methods.append(outcome.method)
            if text:
                outcome = await self.engine.send_text(
                    row["group_id"], text, account_id=row["account_id"], answering=row.get("user_id"),
                    quote_token=None if media else store.quote_token(row.get("seq")),
                )
                if not outcome.ok:
                    if media:  # the media is already in the group; record what landed
                        store.finish_turn(turn_id, None, media=media)
                    return web.json_response({"error": outcome.error}, status=502)
                methods.append(outcome.method)
            store.finish_turn(turn_id, text or None, media=media)
            return web.json_response({"ok": True, "method": "+".join(methods)})

        async def send(request: web.Request) -> web.Response:
            body = await request.json()
            account = self._account(request, body)
            group = self._group(account, body.get("group"))
            text, media = _message_fields(body)
            dry = _dry_run(body, text, media)
            if dry is not None:
                return dry
            methods = []
            if media:
                outcome = await self.engine.send_media(group.group_id, media, account_id=account.account_id)
                if not outcome.ok:
                    return web.json_response({"error": outcome.error}, status=502)
                methods.append(outcome.method)
            if text:  # with media, the text follows it as a caption
                outcome = await self.engine.send_text(group.group_id, text, account_id=account.account_id)
                if not outcome.ok:
                    return web.json_response({"error": outcome.error}, status=502)
                methods.append(outcome.method)
            return web.json_response({"ok": True, "method": "+".join(methods)})

        async def create_draft(request: web.Request) -> web.Response:
            body = await request.json()
            account = self._account(request, body)
            group = self._group(account, body.get("group"))
            text, media = _message_fields(body)
            send_at = _parse_send_at(body.get("send_at"), account)
            if not account.admins:
                return web.json_response({"error": "no admin to approve drafts"}, status=409)
            dry = _dry_run(body, text, media)
            if dry is not None:
                return dry
            try:
                draft = await self.drafts.create(
                    account, group.group_id, text, media, send_at, str(body.get("note") or "").strip()
                )
            except LineApiError as exc:
                return web.json_response({"error": f"preview to admin failed: {exc}"}, status=502)
            return web.json_response({"draft": draft}, status=201)

        async def list_drafts(request: web.Request) -> web.Response:
            rows = store.list_drafts(request.query.get("status") or None)
            return web.json_response({"drafts": [self.drafts.describe(r) for r in rows]})

        def draft_or_404(request: web.Request) -> dict[str, Any]:
            draft = store.get_draft(int(request.match_info["draft_id"]))
            if draft is None:
                raise web.HTTPNotFound(text="unknown draft")
            return draft

        async def get_draft(request: web.Request) -> web.Response:
            return web.json_response({"draft": self.drafts.describe(draft_or_404(request))})

        async def edit_draft(request: web.Request) -> web.Response:
            draft = draft_or_404(request)
            body = await request.json()
            if not isinstance(body, dict):
                raise web.HTTPBadRequest(text="JSON object required")
            account = self.engine.accounts[draft["account_id"]]
            changes: dict[str, Any] = {}
            if "text" in body or any(f in body for f in MEDIA_FIELDS):
                changes["text"], changes["media"] = _message_fields(body)
            if "send_at" in body:
                changes["send_at_ms"] = _parse_send_at(body.get("send_at"), account)
            if "note" in body:
                changes["note"] = str(body.get("note") or "").strip()
            if not changes:
                raise web.HTTPBadRequest(text="nothing to change")
            try:
                edited = await self.drafts.edit(draft["id"], **changes)
            except LineApiError as exc:
                return web.json_response({"error": f"preview to admin failed: {exc}"}, status=502)
            if edited is None:
                return web.json_response({"error": f"draft is {draft['status']}"}, status=409)
            return web.json_response({"draft": edited})

        async def cancel_draft(request: web.Request) -> web.Response:
            draft = draft_or_404(request)
            if not self.drafts.cancel(draft["id"]):
                return web.json_response({"error": f"draft is {draft['status']}"}, status=409)
            return web.json_response({"draft": self.drafts.describe(store.get_draft(draft["id"]))})

        app = web.Application(middlewares=[auth], client_max_size=256 * 1024)
        app.router.add_post("/api/v1/drafts", create_draft)
        app.router.add_get("/api/v1/drafts", list_drafts)
        app.router.add_get("/api/v1/drafts/{draft_id:\\d+}", get_draft)
        app.router.add_patch("/api/v1/drafts/{draft_id:\\d+}", edit_draft)
        app.router.add_delete("/api/v1/drafts/{draft_id:\\d+}", cancel_draft)
        app.router.add_get("/api/v1/groups", groups)
        app.router.add_post("/api/v1/groups/bind", bind)
        app.router.add_get("/api/v1/messages", messages)
        app.router.add_get("/api/v1/summary", summary)
        app.router.add_get("/api/v1/turns", turns)
        app.router.add_post("/api/v1/turns/{turn_id:\\d+}/claim", claim)
        app.router.add_post("/api/v1/turns/{turn_id:\\d+}/reply", reply)
        app.router.add_post("/api/v1/send", send)
        return app

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        if not self.accounts or not all(a.has_credentials for a in self.accounts):
            raise SystemExit("every account needs channel_access_token and channel_secret")
        self._session = aiohttp.ClientSession()
        self.engine.attach_session(self._session)
        self.engine.load_documents()
        for app, host, port in ((self.webhook_app(), self.host, self.port),):
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            await web.TCPSite(runner, host, port).start()
            self._runners.append(runner)
        for account in self.accounts:
            logger.info(
                "[line_platform] account=%s webhook_path=%s reply_first=%s groups=%d admins=%d",
                account.account_id, account.webhook_path, account.reply_first, len(account.groups),
                len(account.admins),
            )
        logger.info("[line_platform] webhook listening on %s:%d", self.host, self.port)
        self._ticker = asyncio.ensure_future(self._tick_drafts())
        if self.api_token:
            runner = web.AppRunner(self.api_app(), access_log=None)
            await runner.setup()
            await web.TCPSite(runner, self.api_host, self.api_port).start()
            self._runners.append(runner)
            logger.info("[line_platform] local API listening on %s:%d", self.api_host, self.api_port)
        else:
            logger.warning("[line_platform] api.token is not set; the local API is disabled")

    async def _tick_drafts(self) -> None:
        """Send approved drafts when their time comes."""
        while True:
            try:
                await self.drafts.send_due()
            except Exception as exc:  # keep ticking; one bad draft must not stop the rest
                logger.error("[line_platform] draft scheduler failed: %s", exc, exc_info=True)
            await asyncio.sleep(self.draft_tick_s)

    async def stop(self) -> None:
        if self._ticker:
            self._ticker.cancel()
            self._ticker = None
        for runner in self._runners:
            await runner.cleanup()
        self._runners = []
        await self.engine.drain()
        if self._session:
            await self._session.close()
            self._session = None
        self.engine.store.close()


def load_config(path: Path) -> dict[str, Any]:
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: top level must be a mapping")
    return data


async def _amain(config_path: Path) -> None:
    config = load_config(config_path)
    llm = config.get("llm") or {}
    completion: Optional[Completion] = None
    if llm.get("enabled", True):
        completion = claude_completion(
            model=str(llm.get("model") or DEFAULT_MODEL), effort=str(llm.get("effort") or "low")
        )
    service = Service(config, completion=completion)
    await service.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await service.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Standalone LINE connector")
    parser.add_argument("--config", type=Path, default=default_data_dir() / "config.yaml")
    parser.add_argument(
        "--seen", action="store_true",
        help="list chats that messaged the bot but are not set up yet (IDs only), then exit",
    )
    args = parser.parse_args()
    if args.seen:
        store = Store()
        for account in accounts_from_extra(load_config(args.config)):
            for chat in store.stats(account.account_id)["unjournaled"]:
                print(f"{chat['chat_type']}\t{chat['chat_id']}\t{chat['count']} event(s)")
        store.close()
        return
    logging.basicConfig(level=os.getenv("LINE_CONNECTOR_LOG", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(_amain(args.config))


if __name__ == "__main__":
    main()
