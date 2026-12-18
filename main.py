import asyncio
import json
import re
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from core.plugin import BasePlugin, PageMenu, PluginPage, Priority, logger, on, register

DEFAULT_LIMITS = {"max_records": 3, "max_chars": 10000}
SEPARATOR = "\n\n"
# Version 0.3 used rendered headers without storing record boundaries.
LEGACY_SEPARATOR = re.compile(
    r'\n\n(?=\[(?:跨会话副本 · (?:用户消息来源|我已回复至)|Linked (?:user message · Source|message · I replied to)) \{"session": )'
)


def validate_limits(limits):
    if (
        not isinstance(limits, dict)
        or limits.keys() != DEFAULT_LIMITS.keys()
        or any(
            type(value) is not int or not 1 <= value <= 2**53 - 1
            for value in limits.values()
        )
    ):
        raise HTTPException(400, "invalidLimits")
    return limits


def transcript_records(message):
    content = message["content"]
    lengths = message["_extra"].get("onebrain_lengths")
    if (
        not isinstance(lengths, list)
        or not lengths
        or not all(type(n) is int and n > 0 for n in lengths)
        or sum(lengths) + len(SEPARATOR) * (len(lengths) - 1) != len(content)
    ):
        return LEGACY_SEPARATOR.split(content)
    records = []
    offset = 0
    for length in lengths:
        records.append(content[offset : offset + length])
        offset += length + len(SEPARATOR)
    return records


def extend_transcript(tail, text, limits):
    if len(tail) != 1:
        return None
    message = tail[0]
    extra = message.get("_extra", {})
    content = message.get("content")
    if (
        message["role"] != "user"
        or extra.get("onebrain_transcript") is not True
        or not isinstance(content, str)
        or len(content) + len(SEPARATOR) + len(text) > limits["max_chars"]
    ):
        return None
    records = transcript_records(message)
    if len(records) >= limits["max_records"]:
        return None
    return {
        **message,
        "content": content + SEPARATOR + text,
        "_extra": {
            **extra,
            "onebrain_lengths": [*(len(r) for r in records), len(text)],
        },
    }


def read_state(path: Path):
    if not path.exists():
        return {"revision": "", "groups": [], "limits": DEFAULT_LIMITS.copy()}
    state = json.loads(path.read_text(encoding="utf-8"))
    state.setdefault("limits", DEFAULT_LIMITS.copy())
    validate_limits(state["limits"])
    return state


def write_state(path, state):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def validate(groups, available, previous):
    if not isinstance(groups, list):
        raise HTTPException(400, "invalid")
    used = set()
    names = set()
    result = []
    for group in groups:
        if not isinstance(group, dict):
            raise HTTPException(400, "invalid")
        name = group.get("name")
        ids = group.get("members")
        if (
            not isinstance(name, str)
            or not 1 <= len(name.strip()) <= 48
            or name.strip().casefold() in names
        ):
            raise HTTPException(400, "nameError")
        if not isinstance(ids, list) or len(ids) < 2:
            raise HTTPException(400, "minimum")
        # Unchanged groups can contain deleted sessions until the operator edits them.
        unchanged = group in previous
        for ident in ids:
            if (
                not isinstance(ident, str)
                or (ident not in available and not unchanged)
                or ident in used
            ):
                raise HTTPException(400, "invalid")
            used.add(ident)
        names.add(name.strip().casefold())
        result.append({"name": name.strip(), "members": ids})
    return result


class OneBrain(BasePlugin):
    async def initialize(self):
        self.lock = asyncio.Lock()
        self.path = (
            await asyncio.to_thread(lambda: self.ctx.get_plugin_data_dir())
        ) / "groups.json"
        self.state = await asyncio.to_thread(read_state, self.path)
        self.seen = {}

    async def terminate(self):
        pass

    @register.page(
        "/dashboard",
        menu=PageMenu(
            label={"zh": "会话绑定", "en": "Session links"}, icon="Connection", order=86
        ),
    )
    def dashboard(self) -> PluginPage:
        return PluginPage.from_folder("./web")

    async def sessions(self):
        sessions = await self.ctx.session_mgr.get_sessions(
            kind="im", include_content=False, recent_first=True
        )
        return [
            {
                "id": s.internal_id,
                "sid": s.sid,
                "title": s.session_title or s.peer_id,
                "type": s.session_type,
                "adapter": s.adapter_name,
            }
            for s in sessions
            if s.internal_id and s.session_type in ("dm", "gm")
        ]

    @register.api(method="GET", path="/groups")
    async def overview(self):
        sessions = await self.sessions()
        return {**self.state, "sessions": sessions}

    @register.api(method="POST", path="/groups")
    async def save(self, payload: dict):
        async with self.lock:
            if payload.get("revision") != self.state["revision"]:
                raise HTTPException(409, "conflict")
            sessions = await self.sessions()
            groups = validate(
                payload.get("groups"), {s["id"] for s in sessions}, self.state["groups"]
            )
            old_limits = self.state["limits"]
            limits = validate_limits(payload.get("limits", old_limits))
            state = {"groups": groups, "revision": uuid4().hex, "limits": limits}
            await asyncio.to_thread(write_state, self.path, state)
            self.state = state
            return {**state, "sessions": sessions}

    @on.im_message(priority=Priority.LOW)
    async def mirror(self, event):
        msg = event.message
        source = event.session
        if (
            msg.is_notice
            or not msg.sender
            or msg.chain.is_empty()
            or str(msg.sender.user_id) == str(msg.self_id)
        ):
            return
        sender = msg.sender
        await self._copy(
            source,
            "user",
            msg.message_id,
            msg.timestamp,
            sender.group_nickname or sender.nickname,
            sender.user_id,
            event.message_repr,
        )

    @on.message_sent(priority=Priority.HIGH)
    async def mirror_reply(self, event, chain, result):
        source = event.session
        if (
            not result.ok
            or result.is_notice
            or not result.history_id
            or not self._members(source)
        ):
            return
        record = await self.ctx.message_history.get_message(
            result.history_id, session_id=source.sid, direction="outgoing"
        )
        if (
            record is None
            or record.status != "sent"
            or record.is_notice
            or record.chain.is_empty()
        ):
            return
        await self._copy(
            source,
            "assistant",
            record.id,
            record.timestamp,
            record.sender_name,
            record.sender_id,
            " ".join(part.repr for part in record.chain),
        )

    def _members(self, source):
        return next(
            (
                g["members"]
                for g in self.state["groups"]
                if source.internal_id in g["members"]
            ),
            (),
        )

    async def _copy(self, source, role, message_id, timestamp, sender, user_id, body):
        if not self.state["groups"]:
            return
        async with self.lock:
            members = self._members(source)
            if not members:
                return
            origin = {
                "session": source.sid,
                "title": source.session_title,
                "sender": sender,
                "user_id": user_id,
                "timestamp": timestamp,
            }
            if role == "assistant":
                label = (
                    "跨会话副本 · 我已回复至"
                    if self.ctx.get_lang() == "zh"
                    else "Linked message · I replied to"
                )
            else:
                label = (
                    "跨会话副本 · 用户消息来源"
                    if self.ctx.get_lang() == "zh"
                    else "Linked user message · Source"
                )
            text = f"[{label} {json.dumps(origin, ensure_ascii=False)}]\n{body}"
            for target in members:
                if target == source.internal_id:
                    continue
                key = (source.internal_id, role, message_id, timestamp, target)
                if message_id and key in self.seen:
                    continue
                try:
                    saved = await self._update_transcript(target, text)
                    if saved and message_id:
                        self.seen[key] = None
                        if len(self.seen) > 4096:
                            del self.seen[next(iter(self.seen))]
                except Exception:
                    logger.exception(
                        f"[OneBrain] Failed to copy {source.sid} to {target}"
                    )

    async def _update_transcript(self, target, text):
        limits = self.state["limits"]
        manager = self.ctx.session_mgr
        # A local turn must never be overwritten by a stale read-modify-write.
        async with manager.maintenance():
            dest = await manager.resolve_session(target)
            if dest.internal_id != target or dest.kind != "im":
                return False
            history = dest.content
            tail = history[-1] if history else []
            merged = extend_transcript(tail, text, limits)
            if merged is not None:
                updated = [*history[:-1], [merged]]
                # update_session would try to reacquire the maintenance lock.
                await manager._save_session(
                    dest.sid,
                    {"content": updated},
                    "session_memory_written",
                    {"session": dest.sid, "old_memory": history, "new_memory": updated},
                )
                return True

        # A full block stays intact. Normal session retention handles old chunks.
        if len(text) > limits["max_chars"]:
            text = text[: limits["max_chars"] - 1] + "…"
        message = {
            "role": "user",
            "content": text,
            "_extra": {"onebrain_transcript": True, "onebrain_lengths": [len(text)]},
        }
        return await manager.update_memory(dest.sid, [message], require_existing=True)
