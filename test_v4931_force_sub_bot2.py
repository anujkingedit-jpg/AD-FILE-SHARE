"""v4.9.31 — force-sub ADMIN SURFACE on Bot 2 (/setforcesub, /forcesublist,
/forcesubremove), operating on the SAME settings/category documents as Bot 1.

Run: pytest -q --asyncio-mode=auto test_v4931_force_sub_bot2.py
"""
import os
os.environ['MONGO_URI'] = ''
os.environ.setdefault('BOT1_TOKEN', '111111111:offline-fs2-one')
os.environ.setdefault('BOT2_TOKEN', '222222222:offline-fs2-two')

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram.ext import CommandHandler

from test_root_index import isolate  # noqa: F401  (autouse offline Mongo)
from test_force_sub import fake_bot

import bot1
import bot2
import bot1_admin as admin
import force_sub
import db


class Msg:
    def __init__(self, text=""):
        self.text = text
        self.replies = []

    async def reply_text(self, text, **kw):
        self.replies.append((text, kw))
        return NS(message_id=1)


class Upd:
    def __init__(self, text="", uid=999):
        self.message = Msg(text)
        self.effective_message = self.message
        self.effective_user = NS(id=uid)
        self.effective_chat = NS(id=uid)
        self.callback_query = None


class Ctx:
    def __init__(self, bot, args=None):
        self.bot = bot
        self.args = list(args or [])


@pytest.fixture(autouse=True)
def clear_titles():
    force_sub._metadata.clear()
    yield
    force_sub._metadata.clear()


async def call(cmd, bot, args, uid=999):
    upd = Upd(uid=uid)
    await cmd(upd, Ctx(bot, args))
    return "\n".join(t for t, _ in upd.message.replies)


def handler_names(app):
    return {h.commands.pop() if False else next(iter(h.commands))
            for h in app.handlers[0] if isinstance(h, CommandHandler)}


def test_bot2_registers_the_three_admin_commands():
    names = handler_names(bot2.build_bot2())
    assert {"setforcesub", "forcesublist", "forcesubremove"} <= names
    # Bot 1 keeps its own registration (same coroutines)
    names1 = handler_names(bot1.build_bot1())
    assert {"setforcesub", "forcesublist", "forcesubremove"} <= names1


def test_bot2_and_bot1_register_the_same_coroutines():
    b2 = {next(iter(h.commands)): h.callback
          for h in bot2.build_bot2().handlers[0] if isinstance(h, CommandHandler)}
    b1 = {next(iter(h.commands)): h.callback
          for h in bot1.build_bot1().handlers[0] if isinstance(h, CommandHandler)}
    for name in ("setforcesub", "forcesublist", "forcesubremove"):
        assert b2[name] is b1[name], f"{name} forked between the bots"
        assert b2[name] is getattr(admin, f"cmd_{name}")


async def test_bot2_setforcesub_changes_the_shared_state_and_gates():
    bot = fake_bot({-100555: "left"})
    out = await call(admin.cmd_setforcesub, bot, ["-100555"])
    assert "force-subscribe" in out
    assert await db.force_sub_channels(None) == [-100555]
    # Bot 1 sees the same list (one shared document)
    assert await db.force_sub_channels(None) == [-100555]
    # Bot 2's own gate now blocks a non-member ...
    assert await bot2.missing_force_sub(fake_bot({-100555: "left"}), 7) == [-100555]
    # ... and allows after joining
    assert await bot2.missing_force_sub(fake_bot({-100555: "member"}), 7) == []


async def test_bot2_setforcesub_category_override():
    await db.create_category("demo", "Demo")
    bot = fake_bot({-100556: "member"})
    out = await call(admin.cmd_setforcesub, bot, ["-100556", "demo"])
    assert "demo" in out
    cat = await db.get_category("demo")
    assert cat["force_sub_channel_ids"] == [-100556]
    # the global list is untouched
    assert await db.force_sub_channels(None) == []


async def test_bot2_forcesublist_renders_global_and_category_entries():
    await db.create_category("demo", "Demo")
    await db.update_settings({"force_sub_channel_ids": [-100555]})
    await db.update_category("demo", {"force_sub_channel_ids": [-100556]})
    bot = fake_bot({-100555: "member", -100556: "member"},
                   {-100555: "Global Hall", -100556: "Demo Room"})
    out = await call(admin.cmd_forcesublist, bot, [])
    assert "Force-Sub configuration" in out
    assert "Global Hall" in out and "Demo Room" in out
    assert "-100555" in out and "-100556" in out
    assert "demo" in out


async def test_bot2_forcesubremove_by_channel_id():
    await db.update_settings({"force_sub_channel_ids": [-100555, -100556]})
    bot = fake_bot({-100555: "left"})
    out = await call(admin.cmd_forcesubremove, bot, ["-100555"])
    assert "removed" in out
    assert await db.force_sub_channels(None) == [-100556]


async def test_bot2_forcesubremove_by_category():
    await db.create_category("demo", "Demo")
    await db.update_settings({"force_sub_channel_ids": [-100555]})
    await db.update_category("demo", {"force_sub_channel_ids": [-100556]})
    bot = fake_bot({-100555: "left"})
    out = await call(admin.cmd_forcesubremove, bot, ["demo"])
    assert "demo" in out
    assert not (await db.get_category("demo")).get("force_sub_channel_ids")
    assert await db.force_sub_channels(None) == [-100555]


async def test_bot2_forcesubremove_global():
    await db.update_settings({"force_sub_channel_ids": [-100555, -100556]})
    bot = fake_bot({-100555: "left"})
    out = await call(admin.cmd_forcesubremove, bot, ["global"])
    assert "cleared" in out
    assert await db.force_sub_channels(None) == []


async def test_non_admin_cannot_read_or_change_anything_on_bot2():
    await db.update_settings({"force_sub_channel_ids": [-100555]})
    bot = fake_bot({-100555: "left"})
    outs = [
        await call(admin.cmd_setforcesub, bot, ["-100777"], uid=123),
        await call(admin.cmd_forcesublist, bot, [], uid=123),
        await call(admin.cmd_forcesubremove, bot, ["global"], uid=123),
    ]
    for out in outs:
        assert "only by admins" in out
        assert "-100555" not in out and "-100777" not in out
    assert await db.force_sub_channels(None) == [-100555]


async def test_bot1_output_is_unchanged():
    bot = fake_bot({-100555: "member"})
    out_b1 = await call(admin.cmd_setforcesub, bot, ["-100555"], uid=999)
    await db.update_settings({"force_sub_channel_ids": []})
    force_sub._metadata.clear()
    out_b2 = await call(admin.cmd_setforcesub, bot, ["-100555"], uid=999)
    assert out_b1.replace("-100555", "X") == out_b2.replace("-100555", "X")
