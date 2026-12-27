import glob
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

import bot.finance  # noqa: F401  (registers the finance.* renderers)
from bot.notify.registry import dispatch, events

from .conftest import fx

CONTRACT = Path(__file__).resolve().parents[3] / "docs" / "bot_contract"


def fake_bot(fail=()):
    bot = MagicMock()

    async def send_message(chat_id, text, **kw):
        if chat_id in fail:
            raise TelegramForbiddenError(
                SendMessage(chat_id=chat_id, text=text), "Forbidden: bot was blocked by the user"
            )
        return SimpleNamespace(message_id=900)

    bot.send_message = AsyncMock(side_effect=send_message)
    bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=1))
    bot.edit_message_text = AsyncMock()
    return bot


async def test_operation_created_channel_and_owner(be):
    env = fx("event.finance.operation_created")
    delivered = await dispatch(env, fake_bot())
    assert delivered and all(d["ok"] for d in delivered)
    d = env["data"]
    if d["notify_owner"]:
        assert d["owner_tg"] in {x["chat_id"] for x in delivered}


async def test_blocked_reported(be):
    env = fx("event.finance.daily_reminder")
    tg = env["data"]["member"]["telegram_id"]
    delivered = await dispatch(env, fake_bot(fail={tg}))
    assert delivered == [
        {"chat_id": tg, "ok": False, "message_id": None, "error_code": 403, "blocked": True}
    ]


async def test_request_created_posts_admin_messages(be):
    env = fx("event.finance.request_created")
    n = env["data"]["request"]["number"]
    be.routes[("POST", f"finance/requests/{n}/admin-messages/")] = None
    await dispatch(env, fake_bot())
    _, path, body, _ = be.calls[-1]
    assert path == f"finance/requests/{n}/admin-messages/"
    assert body["messages"] and all(len(p) == 2 for p in body["messages"])


async def test_every_finance_fixture_renders(be):
    for f in glob.glob(str(CONTRACT / "event.finance.*.json")):
        env = json.load(open(f, encoding="utf-8"))
        assert env["event"] in events(), env["event"]
        if env["event"] in ("finance.ready_card", "finance.month_excel", "finance.month_submitted"):
            continue  # need the backend (card.png / excel)
        n = env["data"].get("request", {}).get("number")
        if n:
            be.routes[("POST", f"finance/requests/{n}/admin-messages/")] = None
        await dispatch(env, fake_bot())


async def test_month_submitted_sends_member_excel(be):
    from bot.backend.client import BackendError, RawResponse

    env = fx("event.finance.month_submitted")
    d = env["data"]
    be.routes[("GET", "finance/month-report/excel/")] = RawResponse(
        b"PK", "application/xlsx", "x.xlsx"
    )
    bot = fake_bot()
    bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=2))
    await dispatch(env, bot)
    calls = [c for c in be.calls if c[1] == "finance/month-report/excel/"]
    assert calls and calls[0][3] == {"month": d["month"], "member": d["member"]["telegram_id"]}
    assert bot.send_document.await_count == len(set(d["admins"]))

    # the backend failing still leaves the text message delivered
    be.routes[("GET", "finance/month-report/excel/")] = BackendError("boom", 500)
    bot = fake_bot()
    bot.send_document = AsyncMock()
    delivered = await dispatch({**env, "id": "other"}, bot)
    assert delivered and bot.send_document.await_count == 0


async def test_salary_due_reminds_the_accountant(be):
    env = fx("event.finance.salary_due")
    bot = fake_bot()
    delivered = await dispatch(env, bot)
    assert {x["chat_id"] for x in delivered} == set(env["data"]["to"])
    text = bot.send_message.call_args.args[1]
    assert env["data"]["workers"][0]["name"] in text and "oylik chiqarish kerak" in text


async def test_advance_requested_card_has_three_buttons(be):
    env = fx("event.finance.advance_requested")
    bot = fake_bot()
    delivered = await dispatch(env, bot)
    assert [x["chat_id"] for x in delivered] == env["data"]["admins"]
    kw = bot.send_message.call_args.kwargs
    text = bot.send_message.call_args.args[1] if len(bot.send_message.call_args.args) > 1 else kw["text"]
    assert "№512" in text and "500.00 $" in text
    datas = [btn.callback_data for row in kw["reply_markup"].inline_keyboard for btn in row]
    assert datas == ["avk:12", "avs:12", "avn:12"]


async def test_warranty_remind_boss_gets_a_notice_not_the_task(be):
    env = fx("event.finance.warranty_remind")
    d = env["data"]
    bot = fake_bot()
    await dispatch(env, bot)
    sent = {c.args[0]: c for c in bot.send_message.call_args_list}
    holder = sent[d["to"][0]]
    assert "kafolat xatini bering" in holder.args[1]
    assert holder.kwargs.get("reply_markup") is not None  # «Kafolat xati berdim»
    boss = sent[d["also_admins"][0]]
    assert "Umid</b> hali kafolat xatini bermadi" in boss.args[1]
    assert "bering" not in boss.args[1] and boss.kwargs.get("reply_markup") is None
