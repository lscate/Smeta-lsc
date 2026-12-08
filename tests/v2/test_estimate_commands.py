"""Estimate-level commands of the constructor: guests, staff, address, and batches."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from v2.api.deps import get_engine
from v2.api.main import app
from v2.api.routers.chat import ChatIntentOperation, _resolve, _Unresolved
from v2.api.routers.estimates import order_batch
from v2.api.schemas.planning import PlanEdit
from v2.bot.main import V2TelegramBot
from v2.core.planning.edits import _proportional

BRIEF = {"guests": 50, "formats": ["buffet"], "budget_per_guest": "5000",
         "grams_per_guest": "700", "city": "Москва"}


@pytest.fixture
def client(catalog_with_rules: Engine) -> Iterator[TestClient]:
    app.dependency_overrides[get_engine] = lambda: catalog_with_rules
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _apply(client: TestClient, estimate_id: int, *edits: dict[str, Any]) -> dict[str, Any]:
    response = client.post(f"/api/estimates/{estimate_id}/proposals/apply", json={"edits": list(edits)})
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _staff(result: dict[str, Any]) -> dict[str, Decimal]:
    return {line["name"]: Decimal(line["quantity"]) for line in result["lines"]
            if line["slot_key"] == "@staff"}


def _categories(result: dict[str, Any]) -> dict[str, Decimal]:
    sums: dict[str, Decimal] = {}
    for line in result["lines"]:
        if not line["is_reserve"] and line["kind"] == "food" and not line["group"]:
            sums[line["slot_key"]] = sums.get(line["slot_key"], Decimal(0)) + Decimal(line["quantity"])
    return sums


def test_portion_split_follows_the_rule_and_keeps_manual_proportions() -> None:
    assert _proportional([Decimal(25), Decimal(25)], 50, 80) == [Decimal(40), Decimal(40)]
    assert _proportional([Decimal(25), Decimal(50), Decimal(25)], 50, 80) == [
        Decimal(40), Decimal(80), Decimal(40)]
    # Hand-tuned 30 + 10 keeps 3 : 1 and the exact rounded sum.
    assert _proportional([Decimal(30), Decimal(10)], 50, 75) == [Decimal(45), Decimal(15)]
    assert sum(_proportional([Decimal(7), Decimal(5), Decimal(3)], 50, 33)) == 10


def test_guests_rescale_menu_staff_and_serving_without_new_dishes(client: TestClient) -> None:
    created = client.post("/api/estimates", json={"brief": BRIEF}).json()
    before = created["result"]
    after = _apply(client, created["id"], {"action": "set_guests", "guests": 80})

    assert after["guests"] == 80
    dishes = lambda result: [line["item_id"] for line in result["lines"] if not line["is_reserve"]]  # noqa: E731
    assert dishes(after) == dishes(before)
    assert set(_categories(after).values()) <= {Decimal(80), Decimal(160)}
    staff = _staff(after)
    assert staff["Официант (стандарт)"] == 4  # ceil(80 / 20)
    assert staff["Питание персонала"] == sum(
        quantity for name, quantity in staff.items() if name != "Питание персонала")
    serving = next(line for line in after["lines"] if line["slot_key"] == "@service")
    assert Decimal(serving["quantity"]) == 80
    assert Decimal(after["totals"]["cost_per_guest"]) == (
        Decimal(after["totals"]["cost"]) / 80).quantize(Decimal("0.01"))


def test_staff_set_by_hand_survives_a_guest_change(client: TestClient) -> None:
    created = client.post("/api/estimates", json={"brief": BRIEF}).json()
    result = _apply(client, created["id"], {"action": "set_staff", "role": "waiter", "quantity": 6},
                    {"action": "set_staff", "role": "cook", "quantity": 2})
    staff = _staff(result)
    assert staff["Официант (стандарт)"] == 6 and staff["Повар (стандарт)"] == 2
    assert staff["Питание персонала"] == 8

    result = _apply(client, created["id"], {"action": "set_guests", "guests": 100})
    assert _staff(result)["Официант (стандарт)"] == 6

    result = _apply(client, created["id"], {"action": "set_staff", "role": "cook", "quantity": 0})
    assert "Повар (стандарт)" not in _staff(result)
    assert _staff(result)["Питание персонала"] == 6


def test_address_outside_moscow_switches_the_delivery_tariff(client: TestClient) -> None:
    created = client.post("/api/estimates", json={"brief": BRIEF}).json()
    delivery = lambda result: next(  # noqa: E731
        Decimal(line["base_price"]) for line in result["lines"] if line["slot_key"] == "@logistics")
    assert delivery(created["result"]) == 4000
    result = _apply(client, created["id"], {"action": "set_address", "address": "Подольск, ул. Ленина, 5",
                                            "city": "Подольск"})
    assert result["address"] == "Подольск, ул. Ленина, 5"
    assert delivery(result) == 6000
    assert client.get(f"/api/estimates/{created['id']}").json()["result"]["address"] == result["address"]


def test_one_proposal_deletes_several_lines_named_in_the_same_view(client: TestClient) -> None:
    created = client.post("/api/estimates", json={"brief": BRIEF}).json()
    food = [line for line in created["result"]["lines"] if not line["is_reserve"]]
    first, third = food[0], food[2]
    result = _apply(client, created["id"],
                    {"action": "delete", "line_id": first["id"]},
                    {"action": "update", "line_id": food[1]["id"], "quantity": "33"},
                    {"action": "delete", "line_id": third["id"]},
                    {"action": "add", "name": "Оливье в яйце", "output": "50", "unit": "гр",
                     "quantity": "50", "base_price": "250"})
    names = [line["name"] for line in result["lines"]]
    assert first["name"] not in names and third["name"] not in names
    assert next(line for line in result["lines"] if line["name"] == food[1]["name"])["quantity"] == "33"
    assert "Оливье в яйце" in names


def test_batch_order_keeps_ids_valid() -> None:
    edits = [PlanEdit(action="delete", line_id=1), PlanEdit(action="add", name="X"),
             PlanEdit(action="delete", line_id=5), PlanEdit(action="set_guests", guests=10),
             PlanEdit(action="update", line_id=3, quantity=Decimal(2)),
             PlanEdit(action="delete", line_id=5)]
    ordered = [(edit.action, edit.line_id) for edit in order_batch(edits)]
    assert ordered == [("update", 3), ("delete", 5), ("delete", 1), ("set_guests", None), ("add", None)]


ESTIMATE = {
    "brief": {"guests": 50, "formats": ["buffet"], "city": "Москва"},
    "result": {"guests": 50, "lines": [
        {"id": 0, "name": "Канапе", "quantity": "25", "slot_key": "buffet.canape", "kind": "food"},
        {"id": 1, "name": "Официант (стандарт)", "quantity": "3", "slot_key": "@staff", "kind": "staff"},
    ]},
}
STAFF = {"waiter": {"line_id": 1, "quantity": Decimal(3)}}


def _op(**values: Any) -> dict[str, Any]:
    return _resolve(ChatIntentOperation(**values), ESTIMATE, STAFF, engine=None)  # type: ignore[arg-type]


def test_relative_changes_are_computed_in_code() -> None:
    assert _op(action="update", target_line_id=0, quantity_delta="10")["quantity"] == "35"
    assert _op(action="update", target_line_id=0, quantity_factor="2")["quantity"] == "50"
    assert _op(action="update", target_line_id=0, quantity_delta="-25") == {"action": "delete", "line_id": 0}
    assert _op(action="set_guests", guests_delta=15) == {"action": "set_guests", "guests": 65}
    assert _op(action="set_staff", role="официант", quantity_delta="2") == {
        "action": "set_staff", "role": "waiter", "quantity": "5"}
    # An update of the waiter row goes through set_staff, so staff meals follow.
    assert _op(action="update", target_line_id=1, quantity="4") == {
        "action": "set_staff", "role": "waiter", "quantity": "4"}
    with pytest.raises(_Unresolved):
        _op(action="delete", target_line_id=9)
    # No quantity named: one per guest.
    assert _op(action="add", dish_name="Торт", manual=True)["quantity"] == "50"
    assert _op(action="add", dish_name="Торт", manual=True, quantity="2")["quantity"] == "2"


def test_bot_describes_applied_commands() -> None:
    before = ESTIMATE["result"]["lines"]
    after = [{"id": 0, "name": "Канапе с лососем", "item_id": 7}]
    rows = V2TelegramBot.describe([
        {"action": "set_guests", "guests": 80},
        {"action": "set_staff", "role": "cook", "quantity": "2"},
        {"action": "delete", "line_id": 0},
        {"action": "add", "item_id": 7, "quantity": "30"},
        {"action": "update", "line_id": 0, "quantity": "40"},
        {"action": "set_address", "address": "Москва, Тверская, 1"},
    ], before, after)
    assert rows == ["Гостей: 80", "Поваров: 2", "Удалено: Канапе", "Добавлено: Канапе с лососем × 30",
                    "Канапе: кол-во 40", "Адрес: Москва, Тверская, 1"]


def test_flattened_model_operations_are_repaired() -> None:
    from v2.api.routers.chat import ChatIntent

    intent = ChatIntent.model_validate({"reply": "", "operations": [
        ".set_guests", {"guests": 80}, {"operation": "delete", "target_line_id": 2},
        {"type": "Set_Staff", "role": "cook", "quantity": 2}]})
    assert [op.action for op in intent.operations] == ["set_guests", "delete", "set_staff"]
    with pytest.raises(_Unresolved):
        _op(action="dance")


def test_bot_prices_are_whole_rubles() -> None:
    assert V2TelegramBot._money("123456.78") == "123 457"
    assert V2TelegramBot._money("2500.40") == "2 500"
    assert V2TelegramBot.describe([{"action": "update", "line_id": 0, "base_price": "250.60"}],
                                  ESTIMATE["result"]["lines"], []) == ["Канапе: цена 251"]
