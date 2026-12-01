"""Drafts an agent (Muse) writes and an admin approves before anything is sent.

Flow: the agent creates a draft (optionally with a send time) through the
local API; every admin gets a preview card in their 1:1 chat with the bot,
with 送出 / 取消 buttons. Nothing reaches the group until an admin taps
送出. A timed draft then waits for its time; an untimed one goes out at once.

Anything that would change what the admin agreed to sends it back for a new
tap: an edit bumps the draft's version (old cards stop working), and an
approval that arrives after the planned time asks again before sending late.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional

from .client import LineApiError

if TYPE_CHECKING:  # pragma: no cover
    from .config import LineAccount
    from .engine import Engine

logger = logging.getLogger(__name__)

LATE_GRACE_MS = 2 * 60 * 1000  # an approval this late still counts as on time
NEAR_WINDOW_MS = 30 * 60 * 1000  # other drafts this close to the same group are flagged
PREVIEW_TEXT_MAX = 1500
KIND_LABELS = {"image": "圖片", "video": "影片", "audio": "音檔", "link": "連結卡片"}
WEEKDAYS = "一二三四五六日"


def _now_ms() -> int:
    return int(time.time() * 1000)


def format_time(ms: Optional[int], offset_hours: float) -> str:
    if ms is None:
        return "你按送出後立刻送"
    when = datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=offset_hours)))
    return f"{when:%m/%d}（{WEEKDAYS[when.weekday()]}）{when:%H:%M}"


class DraftDesk:
    def __init__(self, engine: "Engine") -> None:
        self.engine = engine
        self.store = engine.store

    # -- agent side -----------------------------------------------------------

    async def create(
        self, account: "LineAccount", group_id: str, text: str, media: Optional[dict[str, Any]],
        send_at_ms: Optional[int], note: str = "",
    ) -> dict[str, Any]:
        draft_id = self.store.create_draft(account.account_id, group_id, text, media, send_at_ms, note)
        draft = self.store.get_draft(draft_id)
        await self._ask(account, draft, "請確認要不要送出")
        return self.describe(draft)

    async def edit(self, draft_id: int, **changes: Any) -> Optional[dict[str, Any]]:
        if not self.store.edit_draft(draft_id, **changes):
            return None
        draft = self.store.get_draft(draft_id)
        await self._ask(self.engine.accounts[draft["account_id"]], draft, "草稿改過了，請重新確認")
        return self.describe(draft)

    def cancel(self, draft_id: int) -> bool:
        return self.store.set_draft_status(draft_id, "cancelled", expect=("pending", "approved"))

    def describe(self, draft: dict[str, Any]) -> dict[str, Any]:
        account = self.engine.accounts.get(draft["account_id"])
        group = account.group(draft["group_id"]) if account else None
        out = {k: draft[k] for k in ("id", "status", "version", "text", "media", "note", "error")}
        out["group"] = group.name if group else ""
        out["send_at"] = self._iso(draft["send_at_ms"], account)
        out["sent_at"] = self._iso(draft.get("sent_ms"), account)
        out["near_drafts"] = self.store.drafts_near(
            draft["account_id"], draft["group_id"], draft["send_at_ms"], NEAR_WINDOW_MS, draft["id"]
        )
        return out

    @staticmethod
    def _iso(ms: Optional[int], account: Optional["LineAccount"]) -> Optional[str]:
        if ms is None:
            return None
        tz = timezone(timedelta(hours=account.utc_offset_hours if account else 8.0))
        return datetime.fromtimestamp(ms / 1000, tz).isoformat(timespec="minutes")

    # -- admin side -----------------------------------------------------------

    async def on_postback(self, account: "LineAccount", admin: str, event: dict[str, Any]) -> None:
        data = str((event.get("postback") or {}).get("data") or "")
        token = event.get("replyToken")
        parts = data.split(":")
        if len(parts) != 4 or parts[0] != "draft":
            return
        try:
            draft_id, version = int(parts[1]), int(parts[2])
        except ValueError:
            return
        action = parts[3]
        draft = self.store.get_draft(draft_id)
        if draft is None or draft["account_id"] != account.account_id:
            await self._answer(account, admin, token, "找不到這份草稿。")
            return
        if draft["version"] != version:
            await self._answer(account, admin, token, f"草稿 #{draft_id} 後來改過了，這張確認卡已失效，請看最新那張。")
            return
        if action == "cancel":
            if self.store.set_draft_status(draft_id, "cancelled", expect=("pending", "approved"), version=version,
                                           decided_by=admin):
                await self._answer(account, admin, token, f"草稿 #{draft_id} 已取消，不會送出。")
            else:
                await self._answer(account, admin, token, self._status_line(draft))
            return
        if action not in {"send", "now"}:
            return
        if draft["status"] != "pending":
            await self._answer(account, admin, token, self._status_line(draft))
            return
        late = draft["send_at_ms"] is not None and draft["send_at_ms"] < _now_ms() - LATE_GRACE_MS
        if action == "send" and late:
            # The planned time has passed: sending now is a different decision.
            when = format_time(draft["send_at_ms"], account.utc_offset_hours)
            await self._answer(account, admin, token, message=self._card(
                account, draft, f"原定 {when} 已經過了，要現在送出嗎？", send_label="現在送出", send_action="now",
            ))
            return
        if not self.store.set_draft_status(draft_id, "approved", expect=("pending",), version=version,
                                           decided_by=admin):
            await self._answer(account, admin, token, self._status_line(self.store.get_draft(draft_id)))
            return
        group = self._group_name(account, draft)
        if action == "send" and draft["send_at_ms"] is not None and draft["send_at_ms"] > _now_ms():
            when = format_time(draft["send_at_ms"], account.utc_offset_hours)
            await self._answer(account, admin, token, f"好，草稿 #{draft_id} 會在 {when} 送到「{group}」。")
            return
        error = await self._deliver(self.store.get_draft(draft_id))
        if error is None:
            await self._answer(account, admin, token, f"草稿 #{draft_id} 已送到「{group}」。")
        else:
            await self._answer(account, admin, token, f"草稿 #{draft_id} 送出失敗：{error}")

    # -- scheduler ------------------------------------------------------------

    async def send_due(self, now_ms: Optional[int] = None) -> list[int]:
        """Send every approved draft whose time has come; tell admins about failures."""
        done = []
        now = now_ms if now_ms is not None else _now_ms()
        for draft in self.store.due_drafts(now):
            account = self.engine.accounts.get(draft["account_id"])
            if account and draft["send_at_ms"] is not None and draft["send_at_ms"] < now - LATE_GRACE_MS:
                # Missed its time (e.g. the service was down): sending late needs a new tap.
                if self.store.set_draft_status(draft["id"], "pending", expect=("approved",)):
                    when = format_time(draft["send_at_ms"], account.utc_offset_hours)
                    card = self._card(account, draft, f"原定 {when} 沒送成，要現在送出嗎？",
                                      send_label="現在送出", send_action="now")
                    for admin in account.admins:
                        await self.engine._client(account.account_id).push_message(admin, [card])
                continue
            error = await self._deliver(draft)
            if error is None:
                done.append(draft["id"])
            elif error != "already handled":
                account = self.engine.accounts.get(draft["account_id"])
                if account:
                    for admin in account.admins:
                        await self.engine.send_text(
                            admin, f"排定的草稿 #{draft['id']} 送出失敗：{error}", account_id=account.account_id,
                            use_reply_token=False,
                        )
        return done

    async def _deliver(self, draft: dict[str, Any]) -> Optional[str]:
        """Send one approved draft; returns None on success or the error."""
        if not self.store.set_draft_status(draft["id"], "sending", expect=("approved",)):
            return "already handled"  # another path is sending it, or it was cancelled
        account = self.engine.accounts.get(draft["account_id"])
        error = None
        if account is None or account.group(draft["group_id"]) is None:
            error = "這個群組已經沒有設定"
        else:
            aid = account.account_id
            if draft["media"]:
                outcome = await self.engine.send_media(draft["group_id"], draft["media"], account_id=aid)
                if not outcome.ok:
                    error = outcome.error
            if error is None and draft["text"]:
                outcome = await self.engine.send_text(draft["group_id"], draft["text"], account_id=aid,
                                                      use_reply_token=False)
                if not outcome.ok:
                    error = outcome.error + ("（媒體已送出，文字沒有）" if draft["media"] else "")
        self.store.set_draft_status(draft["id"], "failed" if error else "sent", expect=("sending",), error=error)
        logger.info("[line_platform] draft %s %s", draft["id"], "failed: " + error if error else "sent")
        return error

    # -- cards ----------------------------------------------------------------

    async def _ask(self, account: "LineAccount", draft: dict[str, Any], headline: str) -> None:
        if not account.admins:
            raise RuntimeError("no admin to approve drafts")
        card = self._card(account, draft, headline)
        for admin in account.admins:
            try:
                await self.engine._client(account.account_id).push_message(admin, [card])
            except LineApiError as exc:
                logger.error("[line_platform] draft preview to admin failed: %s", exc)
                raise

    def _card(
        self, account: "LineAccount", draft: dict[str, Any], headline: str, *,
        send_label: str = "送出", send_action: str = "send",
    ) -> dict[str, Any]:
        bot = account.bot_names[0] if account.bot_names else "機器人"
        group = self._group_name(account, draft)
        lines = [f"群組：{group}", f"時間：{format_time(draft['send_at_ms'], account.utc_offset_hours)}"]
        media = draft.get("media")
        if media:
            label = KIND_LABELS.get(media.get("kind"), media.get("kind"))
            extra = f"（{media['title']}）" if media.get("title") else ""
            lines.append(f"附件：{label}{extra} {media.get('url')}")
        if draft.get("note"):
            lines.append(f"說明：{draft['note']}")
        near = self.store.drafts_near(draft["account_id"], draft["group_id"], draft["send_at_ms"], NEAR_WINDOW_MS,
                                      draft["id"])
        if near:
            lines.append("注意：同一群組前後 30 分鐘內還有草稿 " + "、".join(f"#{n}" for n in near))
        text = draft.get("text") or "（沒有文字）"
        if len(text) > PREVIEW_TEXT_MAX:
            text = text[:PREVIEW_TEXT_MAX] + "…（太長，只顯示前段）"
        data = f"draft:{draft['id']}:{draft['version']}"
        return {
            "type": "flex",
            "altText": f"{bot}擬了一則要送到「{group}」的訊息：{headline}"[:400],
            "contents": {
                "type": "bubble",
                "body": {
                    "type": "box", "layout": "vertical", "spacing": "md",
                    "contents": [
                        {"type": "text", "text": f"{bot}擬稿 #{draft['id']}：{headline}", "weight": "bold", "wrap": True},
                        {"type": "text", "text": "\n".join(lines), "size": "sm", "color": "#666666", "wrap": True},
                        {"type": "separator"},
                        {"type": "text", "text": text, "wrap": True},
                    ],
                },
                "footer": {
                    "type": "box", "layout": "horizontal", "spacing": "md",
                    "contents": [
                        {"type": "button", "style": "primary", "action": {
                            "type": "postback", "label": send_label, "data": f"{data}:{send_action}",
                            "displayText": f"{send_label}草稿 #{draft['id']}",
                        }},
                        {"type": "button", "style": "secondary", "action": {
                            "type": "postback", "label": "取消", "data": f"{data}:cancel",
                            "displayText": f"取消草稿 #{draft['id']}",
                        }},
                    ],
                },
            },
        }

    def _group_name(self, account: "LineAccount", draft: dict[str, Any]) -> str:
        group = account.group(draft["group_id"])
        return group.name if group else draft["group_id"]

    @staticmethod
    def _status_line(draft: Optional[dict[str, Any]]) -> str:
        if draft is None:
            return "找不到這份草稿。"
        state = {"approved": "已經確認、等時間送出", "sending": "正在送出", "sent": "已經送出",
                 "failed": "送出失敗", "cancelled": "已取消", "pending": "還在等確認"}.get(draft["status"], draft["status"])
        return f"草稿 #{draft['id']} {state}，這次沒有動作。"

    async def _answer(
        self, account: "LineAccount", admin: str, token: Optional[str], text: Optional[str] = None, *,
        message: Optional[dict[str, Any]] = None,
    ) -> None:
        """Answer a tap with its reply token (free); push if the token fails."""
        msg = message or {"type": "text", "text": text or ""}
        client = self.engine._client(account.account_id)
        if token:
            try:
                await client.reply_message(token, [msg])
                return
            except LineApiError as exc:
                logger.info("[line_platform] draft reply token rejected (%s); pushing", exc.status)
        await client.push_message(admin, [msg])
