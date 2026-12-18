import asyncio
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core.chat.message_history import MessageHistoryService
from core.chat.message_utils import (
    KiraIMMessage,
    KiraIMSentResult,
    KiraMessageBatchEvent,
    KiraMessageEvent,
    MessageChain,
)
from core.chat.session import User
from core.chat.session_manager import SessionManager
from core.db.db_mgr import DatabaseManager
from core.db.service import DatabaseService
from core.prompt_manager import Prompt
from core.provider import LLMRequest

plugin = import_module(f"data.plugins.{Path(__file__).resolve().parents[1].name}.main")
OneBrain = plugin.OneBrain
extend_transcript = plugin.extend_transcript
transcript_records = plugin.transcript_records
validate_limits = plugin.validate_limits


@pytest.mark.asyncio
async def test_shared_context(tmp_path):
    db = DatabaseManager(f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}")
    await db.init()
    try:
        service = DatabaseService(db)
        await service.init_tables()
        manager = SessionManager(
            service, {"bot_config": {"bot": {"max_memory_length": 3}}}
        )
        ctx = SimpleNamespace(
            session_mgr=manager,
            get_plugin_data_dir=lambda: tmp_path,
            get_lang=lambda: "zh",
        )
        plugin = OneBrain(ctx, {})
        await plugin.initialize()
        ids = [
            (await manager.get_session(sid, ensure_session=True)).internal_id
            for sid in ["qq:dm:a", "tg:dm:b", "web:gm:c", "qq:dm:d"]
        ]
        assert len((await plugin.overview())["sessions"]) == 4
        group = {"name": "home", "members": ids[:3]}
        for invalid in [ids[:1], ids[:2] * 2, [ids[0], "missing"]]:
            with pytest.raises(HTTPException):
                await plugin.save(
                    {"revision": "", "groups": [dict(group, members=invalid)]}
                )
        result = await plugin.save({"revision": "", "groups": [group]})
        with pytest.raises(HTTPException) as conflict:
            await plugin.save({"revision": "", "groups": []})
        assert conflict.value.status_code == 409
        await plugin.initialize()
        assert (await plugin.overview())["groups"] == [group]

        def event(i=0):
            msg = KiraIMMessage(
                "m",
                "bot",
                MessageChain().text("hello"),
                123,
                sender=User("ab"[i], "Me"),
            )
            incoming = KiraMessageEvent(
                [], 123, msg, adapter=SimpleNamespace(name=["qq", "tg"][i])
            )
            incoming.session.internal_id = ids[i]
            return incoming

        async def history(i):
            return (await manager.resolve_session(ids[i])).flatten_content()

        await asyncio.gather(plugin.mirror(event()), plugin.mirror(event()))
        assert not await history(0) and not await history(3)
        for i in [1, 2]:
            rows = await history(i)
            assert len(rows) == 1 and rows[0]["role"] == "user"
            assert all(
                token in rows[0]["content"] for token in ["qq:dm:a", "Me", "hello"]
            )
        await plugin.mirror(event(1))
        assert "tg:dm:b" in (await history(0))[0]["content"]
        rows = await history(2)
        assert len(rows) == 1
        assert rows[0]["content"].index("qq:dm:a") < rows[0]["content"].index("tg:dm:b")
        await manager.delete_session("web:gm:c")
        await plugin.initialize()
        await plugin.mirror(event())
        assert await manager.get_session("web:gm:c") is None
        new_id = (
            await manager.get_session("web:gm:c", ensure_session=True)
        ).internal_id
        other = {"name": "other", "members": [new_id, ids[3]]}
        result = await plugin.save(
            {"revision": result["revision"], "groups": [group, other]}
        )
        await plugin.mirror(event(1))
        assert not (await manager.resolve_session(new_id)).flatten_content()
        await plugin.save({"revision": result["revision"], "groups": []})
        await plugin.initialize()
        await plugin.mirror(event(1))
        assert len(await history(0)) == 1
        assert (await history(0))[0]["content"].count("hello") == 2
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_archived_replies(tmp_path):
    db = DatabaseManager(f"sqlite+aiosqlite:///{(tmp_path / 'replies.db').as_posix()}")
    await db.init()
    try:
        service = DatabaseService(db)
        await service.init_tables()
        manager = SessionManager(
            service, {"bot_config": {"bot": {"max_memory_length": 10}}}
        )
        archive = MessageHistoryService(service, manager)
        plugin = OneBrain(
            SimpleNamespace(
                session_mgr=manager,
                message_history=archive,
                get_plugin_data_dir=lambda: tmp_path,
                get_lang=lambda: "zh",
            ),
            {},
        )
        await plugin.initialize()
        source, target, other = [
            await manager.get_session(sid, ensure_session=True)
            for sid in ("qq:dm:a", "tg:dm:b", "qq:dm:c")
        ]
        await plugin.save(
            {
                "revision": "",
                "groups": [
                    {
                        "name": "home",
                        "members": [source.internal_id, target.internal_id],
                    }
                ],
            }
        )
        event = KiraMessageBatchEvent([], 100, session=source)
        chain = MessageChain().text("unarchived")

        async def record(text, sid=source.sid, status="sent"):
            rid = await archive.record_outgoing(
                sid,
                MessageChain().text(text),
                platform="qq",
                self_id="bot",
                sender_name="Coo",
            )
            if status != "pending":
                await archive.finish_outgoing(rid, status=status)
            return KiraIMSentResult(history_id=rid)

        for status in ["pending", "unknown", "failed"]:
            await plugin.mirror_reply(
                event, chain, await record("ignored", status=status)
            )
        await plugin.mirror_reply(event, chain, await record("unrelated", other.sid))
        await plugin.mirror_reply(event, chain, KiraIMSentResult())
        failed = await record("failed receipt")
        failed.ok = False
        await plugin.mirror_reply(event, chain, failed)
        incoming = KiraMessageEvent(
            [],
            100,
            KiraIMMessage(
                "m",
                "bot",
                MessageChain().text("Name my cat"),
                100,
                sender=User("a", "Me"),
            ),
            adapter=SimpleNamespace(name="qq"),
        )
        incoming.session.internal_id = source.internal_id
        await plugin.mirror(incoming)
        for text in ["Name suggestion", "Milk Candy"]:
            result = await record(text)
            await plugin.mirror_reply(event, chain, result)
            await plugin.mirror_reply(event, chain, result)
        rows = (await manager.get_session(target.sid)).flatten_content()
        assert len(rows) == 1 and rows[0]["role"] == "user"
        transcript = rows[0]["content"]
        assert [part.splitlines()[-1] for part in transcript.split("\n\n")] == [
            "Name my cat",
            "Name suggestion",
            "Milk Candy",
        ]
        assert transcript.count(source.sid) == 3 and transcript.count("Coo") == 2
        xml = "<msg>Local answer</msg>"
        await manager.update_memory(
            target.sid,
            [
                {"role": "user", "content": "Local question"},
                {"role": "assistant", "content": xml},
            ],
        )
        await plugin.mirror_reply(event, chain, await record("After local reply"))
        await manager.update_memory(
            target.sid, [{"role": "user", "content": transcript}]
        )
        await plugin.mirror_reply(event, chain, await record("After local user"))
        rows = (await manager.get_session(target.sid)).flatten_content()
        assert [row["role"] for row in rows] == [
            "user",
            "user",
            "assistant",
            "user",
            "user",
            "user",
        ]
        assert rows[0]["content"] == rows[4]["content"] == transcript
        assert rows[2]["content"] == xml
        assert rows[3]["content"].endswith("After local reply")
        assert rows[5]["content"].endswith("After local user")
        request = LLMRequest(messages=rows, user_prompt=[Prompt("Current question")])
        request.assemble_prompt()
        assert [m.content for m in request.messages if m.role == "assistant"] == [xml]
        assert request.messages[-1].role == "user"
        assert request.messages[-1].content.strip() == "Current question"
        assert request.messages[-2].content.endswith("After local user")
        assert all("_extra" not in m.to_dict() for m in request.messages)
        for session in [source, other]:
            assert not (await manager.get_session(session.sid)).content
    finally:
        await db.dispose()


@pytest.mark.parametrize("invalid", [0, -1, True, 1.5, "30", None, 2**53])
def test_invalid_limits(invalid):
    for field in ("max_records", "max_chars"):
        with pytest.raises(HTTPException) as error:
            validate_limits({"max_records": 3, "max_chars": 10000, field: invalid})
        assert error.value.status_code == 400


def test_transcript_limits():
    first = "a\n\nb"
    tail = [
        {
            "role": "user",
            "content": first,
            "_extra": {"onebrain_transcript": True, "onebrain_lengths": [4]},
        }
    ]
    limits = {"max_records": 2, "max_chars": 8}
    exact = extend_transcript(tail, "🍬猫", limits)
    assert transcript_records(exact) == [first, "🍬猫"]
    assert len(exact["content"]) == 8
    assert extend_transcript(tail, "🍬猫", dict(limits, max_chars=7)) is None
    assert extend_transcript([exact], "next", dict(limits, max_chars=100)) is None
    fake_header = 'one\n\n[Linked user message · Source {"session": "x"}]\ntwo'
    assert transcript_records(
        extend_transcript(tail, fake_header, dict(limits, max_chars=500))
    ) == [first, fake_header]


@pytest.mark.asyncio
async def test_limit_save_and_legacy_transcript(tmp_path):
    db = DatabaseManager(f"sqlite+aiosqlite:///{(tmp_path / 'limits.db').as_posix()}")
    await db.init()
    try:
        service = DatabaseService(db)
        await service.init_tables()
        manager = SessionManager(
            service, {"bot_config": {"bot": {"max_memory_length": 10}}}
        )
        ctx = SimpleNamespace(session_mgr=manager, get_plugin_data_dir=lambda: tmp_path)
        plugin = OneBrain(ctx, {})
        (tmp_path / "groups.json").write_text(
            '{"revision":"old","groups":[]}', encoding="utf8"
        )
        await plugin.initialize()
        assert (await plugin.overview())["limits"] == {
            "max_records": 3,
            "max_chars": 10000,
        }
        a, b = [
            await manager.get_session(sid, ensure_session=True)
            for sid in ("qq:dm:a", "tg:dm:b")
        ]
        group = {"name": "home", "members": [a.internal_id, b.internal_id]}
        local = {"role": "user", "content": "local"}
        await manager.update_memory(b.sid, [local])
        old = '[跨会话副本 · 用户消息来源 {"session": "qq:dm:a"}]\nold'
        new = '[Linked message · I replied to {"session": "qq:dm:a"}]\nnew\n\nparagraph'
        await manager.update_memory(
            b.sid,
            [
                {
                    "role": "user",
                    "content": old + "\n\n" + new,
                    "_extra": {"onebrain_transcript": True},
                }
            ],
        )

        async def rows():
            return (await manager.get_session(b.sid)).flatten_content()

        identity = (await rows())[-1]["_extra"]["llm_message_id"]
        result = await plugin.save(
            {
                "revision": "old",
                "groups": [group],
                "limits": {"max_records": 1, "max_chars": 300},
            }
        )
        assert transcript_records((await rows())[-1]) == [old, new]
        await plugin.initialize()
        assert plugin.state["limits"] == {"max_records": 1, "max_chars": 300}
        await plugin._update_transcript(b.internal_id, "123456")
        assert (await rows())[-1]["content"] == "123456"
        result = await plugin.save(
            {
                "revision": result["revision"],
                "groups": [group],
                "limits": {"max_records": 3, "max_chars": 5},
            }
        )
        assert (await rows())[-1]["content"] == "123456"
        for item in ["abcdef", "a", "bb", "c"]:
            await plugin._update_transcript(b.internal_id, item)
        current = await rows()
        assert [r["content"] for r in current] == [
            "local",
            old + "\n\n" + new,
            "123456",
            "abcd…",
            "a\n\nbb",
            "c",
        ]
        assert current[1]["_extra"]["llm_message_id"] == identity
        assert len({r["_extra"]["llm_message_id"] for r in current}) == len(current)
        assert all(r["role"] == "user" for r in current)
        await plugin.save({"revision": result["revision"], "groups": []})
        assert plugin.state["limits"] == {"max_records": 3, "max_chars": 5}
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_default_rollover_uses_session_retention(tmp_path):
    db = DatabaseManager(f"sqlite+aiosqlite:///{(tmp_path / 'rollover.db').as_posix()}")
    await db.init()
    try:
        service = DatabaseService(db)
        await service.init_tables()
        manager = SessionManager(
            service, {"bot_config": {"bot": {"max_memory_length": 2}}}
        )
        plugin = OneBrain(
            SimpleNamespace(session_mgr=manager, get_plugin_data_dir=lambda: tmp_path),
            {},
        )
        await plugin.initialize()
        dest = await manager.get_session("qq:dm:a", ensure_session=True)

        async def blocks():
            session = await manager.get_session(dest.sid)
            assert all(
                len(chunk) == 1 and chunk[0]["role"] == "user"
                for chunk in session.content
            )
            return [transcript_records(chunk[0]) for chunk in session.content]

        for i in range(1, 5):
            await plugin._update_transcript(dest.internal_id, str(i))
        assert await blocks() == [["1", "2", "3"], ["4"]]
        await plugin.initialize()
        for i in range(5, 8):
            await plugin._update_transcript(dest.internal_id, str(i))
        assert await blocks() == [["4", "5", "6"], ["7"]]
    finally:
        await db.dispose()
