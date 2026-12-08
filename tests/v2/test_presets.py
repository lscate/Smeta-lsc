"""Typical estimates: seeded once, edited by hand, copied into new estimates."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from v2.api.deps import get_engine
from v2.api.main import app
from v2.bot.main import V2TelegramBot


@pytest.fixture
def client(catalog_with_rules: Engine) -> Iterator[TestClient]:
    app.dependency_overrides[get_engine] = lambda: catalog_with_rules
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_presets_are_a_three_by_three_matrix_seeded_once(client: TestClient) -> None:
    listed = client.get("/api/presets").json()["presets"]
    assert len(listed) == 9 and not any(preset["estimate_id"] for preset in listed)

    seeded = client.post("/api/presets/seed").json()
    assert len(seeded["created"]) == 9
    by_key = {preset["key"]: preset for preset in seeded["presets"]}
    assert by_key["buffet.budget"]["default_budget_per_guest"] == "3922"
    assert by_key["banquet.premium"]["default_budget_per_guest"] == "32149"
    assert by_key["coffee_break.middle"]["default_budget_per_guest"] == "3443"
    assert all(preset["cost_per_guest"] for preset in seeded["presets"])

    assert client.post("/api/presets/seed").json()["created"] == []


def test_manual_edits_travel_into_the_copy_but_not_back(client: TestClient) -> None:
    client.post("/api/presets/seed")
    preset = next(p for p in client.get("/api/presets").json()["presets"] if p["key"] == "buffet.middle")
    source = client.get(f"/api/estimates/{preset['estimate_id']}").json()
    line = next(line for line in source["result"]["lines"] if not line["is_reserve"])
    client.delete(f"/api/estimates/{preset['estimate_id']}/lines/{line['id']}")

    copy = client.post("/api/presets/buffet.middle/instantiate").json()
    assert copy["id"] != preset["estimate_id"]
    assert line["name"] not in {row["name"] for row in copy["result"]["lines"]}

    client.post(f"/api/estimates/{copy['id']}/lines", json={"edit": {
        "action": "add", "name": "Оливье в яйце", "quantity": "50", "output": "50",
        "unit": "гр", "base_price": "250"}})
    original = client.get(f"/api/estimates/{preset['estimate_id']}").json()
    assert "Оливье в яйце" not in {row["name"] for row in original["result"]["lines"]}
    assert len(original["edits"]) == 1


def test_reset_rebuilds_the_preset_and_keeps_the_edited_estimate(client: TestClient) -> None:
    client.post("/api/presets/seed")
    before = next(p for p in client.get("/api/presets").json()["presets"] if p["key"] == "coffee_break.budget")
    reset = client.post("/api/presets/coffee_break.budget/reset").json()
    assert reset["estimate_id"] != before["estimate_id"]
    assert client.get(f"/api/estimates/{before['estimate_id']}").status_code == 200


def test_unknown_or_unseeded_preset(client: TestClient) -> None:
    assert client.post("/api/presets/buffet.luxury/instantiate").status_code == 404
    assert client.post("/api/presets/buffet.budget/instantiate").json()["error"]["code"] == "PRESET_NOT_SEEDED"


def test_bot_buttons_show_prices_rounded_to_hundreds() -> None:
    assert V2TelegramBot._rounded("3922") == "3 900"
    assert V2TelegramBot._rounded("10928.40") == "10 900"
    assert V2TelegramBot._rounded("19450") == "19 500"
    presets = [
        {"key": f"{fmt}.{level}", "format_title": title, "level": level, "level_title": level_title,
         "estimate_id": 1, "cost_per_guest": cost, "default_budget_per_guest": cost}
        for fmt, title, costs in (("buffet", "Фуршет", ("3922", "7425", "10928")),
                                  ("banquet", "Банкет", ("6652", "19401", "32149")))
        for (level, level_title), cost in zip(
            (("budget", "Бюджет"), ("middle", "Средний"), ("premium", "Премиум")), costs, strict=True)
    ]
    rows = V2TelegramBot._preset_rows(presets)
    assert [button.text for button in rows[0]] == ["Бюджет", "Средний", "Премиум"]
    assert [button.text for button in rows[2]] == ["3 900 ₽", "7 400 ₽", "10 900 ₽"]
    assert [button.callback_data for button in rows[4]] == [
        "preset:banquet.budget", "preset:banquet.middle", "preset:banquet.premium"]


def test_new_menu_resets_the_chat_and_shows_the_matrix_last(tmp_path) -> None:
    import asyncio
    from types import SimpleNamespace

    from v2.bot.main import NEW_MENU
    from v2.bot.store import BotStore

    sent: list[tuple[str, object]] = []
    deleted: list[int] = []

    class FakeBot:
        async def send_message(self, chat_id, text, reply_markup=None):
            sent.append((text, reply_markup))
            return SimpleNamespace(message_id=100 + len(sent))

        async def delete_message(self, chat_id, message_id):
            deleted.append(message_id)

    class FakeApi:
        async def presets(self):
            return [{"key": "buffet.budget", "format_title": "Фуршет", "level": "budget",
                     "level_title": "Бюджет", "estimate_id": 9, "cost_per_guest": "3920.00",
                     "default_budget_per_guest": "3922"}]

    store = BotStore(tmp_path / "bot.sqlite3")
    store.save(1, estimate_id=42, mode="view", pending=[{"action": "delete", "line_id": 1}],
               history=[{"role": "user", "content": "x"}], panel_message_id=7, keyboard_message_id=6)
    bot = V2TelegramBot(FakeBot(), FakeApi(), store, "http://web")

    asyncio.run(bot._reset(1))

    state = store.get(1)
    assert (state["estimate_id"], state["mode"], state["pending"], state["history"]) == (None, "brief", [], [])
    assert deleted == [6, 7]
    keyboard_text, keyboard = sent[0]
    assert keyboard.keyboard[0][0].text == NEW_MENU and keyboard.is_persistent
    panel_text, panel = sent[1]
    assert "типовую смету" in panel_text
    assert panel.inline_keyboard[2][0].callback_data == "preset:buffet.budget"
    assert (state["keyboard_message_id"], state["panel_message_id"]) == (101, 102)
