"""`/api/rules` — the contract the rules page binds to (06-api.md, «Правила»).

The stage's DoD lives here as a test: the composition of a buffet changes by editing a
template over HTTP, and no line of Python changes with it.
"""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from v2.api.deps import get_engine
from v2.api.main import app
from v2.core.rules import yaml_io


@pytest.fixture
def client(catalog_with_rules: Engine) -> Iterator[TestClient]:
    app.dependency_overrides[get_engine] = lambda: catalog_with_rules
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def _template(client: TestClient, event_format: str = "buffet") -> dict:
    response = client.get(f"/api/rules/templates/{event_format}")
    assert response.status_code == 200
    return response.json()


# ------------------------------------------------------------------------- норм ы -----


def test_rules_come_with_their_version(client: TestClient) -> None:
    body = client.get("/api/rules").json()
    assert body["version"] == "v0001"
    assert set(body["rules"]) == {
        "staff",
        "service",
        "logistics",
        "money",
        "weight",
        "selection",
        "shared_plates",
        "catalog",
    }
    assert body["validation"]["ok"] is True


def test_norms_leave_as_strings(client: TestClient) -> None:
    """0.1 в JSON стало бы float и вернулось бы в базу с дрейфом."""
    money = client.get("/api/rules").json()["rules"]["money"]
    assert money["commission_percent"] == "0"
    assert money["budget_min"] == "0.10"
    assert all(isinstance(value, str | list) for value in money.values())


def test_each_norm_carries_its_explanation_and_v1_value(client: TestClient) -> None:
    groups = {group["key"]: group for group in client.get("/api/rules").json()["groups"]}
    assert groups["staff"]["title"] == "Персонал"
    waiters = next(f for f in groups["staff"]["fields"] if f["name"] == "waiters_per_guests")
    assert "официант" in waiters["description"]
    assert waiters["v1"] == "банкет 1/10, фуршет и кофе-брейк 1/30"
    assert "1 на 20" in waiters["description"]


def test_saving_norms_through_yaml_creates_a_version(client: TestClient) -> None:
    text = client.get("/api/rules").json()["yaml"].replace(
        "commission_percent: 0", "commission_percent: 12"
    )
    saved = client.put(
        "/api/rules", json={"yaml": text, "author": "менеджер", "note": "подняли комиссию"}
    ).json()
    assert saved == {"version": "v0002", "created": True, "changed": ["money"]}
    body = client.get("/api/rules").json()
    assert body["rules"]["money"]["commission_percent"] == "12"
    assert body["note"] == "подняли комиссию"


def test_saving_unchanged_norms_invents_no_version(client: TestClient) -> None:
    payload = client.get("/api/rules").json()["rules"]
    saved = client.put("/api/rules", json={"rules": payload, "author": "менеджер"}).json()
    assert saved == {"version": "v0001", "created": False, "changed": []}


def test_impossible_commission_is_refused(client: TestClient) -> None:
    rules = client.get("/api/rules").json()["rules"]
    rules["money"]["commission_percent"] = "500"
    response = client.put("/api/rules", json={"rules": rules})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "RULES_INVALID"
    assert "COMMISSION_RANGE" in {finding["code"] for finding in error["findings"]}
    assert client.get("/api/rules").json()["version"] == "v0001"


def test_broken_yaml_names_the_line(client: TestClient) -> None:
    response = client.put("/api/rules", json={"yaml": "staff:\n  a: 1\n   b: 2\n"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "YAML_INVALID"
    assert "строка" in response.json()["error"]["message"]


def test_empty_payload_is_refused(client: TestClient) -> None:
    response = client.put("/api/rules", json={"author": "менеджер"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "PAYLOAD_MISSING"


def test_version_history(client: TestClient) -> None:
    rules = client.get("/api/rules").json()["rules"]
    rules["money"]["commission_percent"] = "12"
    client.put("/api/rules", json={"rules": rules, "author": "менеджер", "note": "тест"})
    versions = client.get("/api/rules/versions").json()
    assert [version["version"] for version in versions] == ["v0002", "v0001"]
    assert versions[0]["note"] == "тест"


# ------------------------------------------------------------------------ шаблоны -----


def test_templates_list_shows_the_sum(client: TestClient) -> None:
    body = client.get("/api/rules/templates").json()
    assert [item["format"] for item in body["templates"]] == [
        "buffet",
        "banquet",
        "coffee_break",
        "delivery",
    ]
    assert all(item["weight_share_total"] == "1.0000" and item["ok"] for item in body["templates"])
    coffee = next(item for item in body["templates"] if item["format"] == "coffee_break")
    assert coffee["default_grams_per_guest"] == "350"


def test_template_carries_its_pools(client: TestClient) -> None:
    """Менеджер правит фильтр и сразу видит, сколько позиций тот отбирает."""
    body = _template(client)
    pools = {pool["slot"]: pool for pool in body["pools"]}
    assert pools["canape"]["size"] > 0
    assert Decimal(pools["canape"]["median"]) > 0
    assert body["validation"]["weight_share_total"] == "1.0000"


def test_template_yaml_round_trips(client: TestClient) -> None:
    body = _template(client, "coffee_break")
    assert yaml_io.load(body["yaml"])["format"] == "coffee_break"
    assert yaml_io.load(body["yaml"])["slots"][0]["key"] == "pastry"


def test_the_composition_of_a_buffet_changes_without_touching_the_code(
    client: TestClient,
) -> None:
    """DoD этапа 2.

    «Без горячего, зато вдвое больше канапе» — это правка шаблона по HTTP: слот удаляется,
    его доля веса расходится по остальным, число видов растёт, и следующий запрос отдаёт
    новый состав. Ни одна строка Python при этом не меняется.
    """
    body = _template(client)
    template = body["template"]
    hot_share = next(slot["weight_share"] for slot in template["slots"] if slot["key"] == "hot")
    slots = [slot for slot in template["slots"] if slot["key"] != "hot"]
    for slot in slots:
        if slot["key"] == "canape":
            slot["count"]["target"] = 6
            slot["count"]["max"] = 8
            slot["weight_share"] = str(Decimal(slot["weight_share"]) + Decimal(hot_share))
    template["slots"] = slots

    saved = client.put(
        "/api/rules/templates/buffet",
        json={"template": template, "author": "менеджер", "note": "без горячего"},
    )
    assert saved.status_code == 200, saved.json()
    assert saved.json()["created"] is True

    after = _template(client)
    keys = [slot["key"] for slot in after["template"]["slots"]]
    assert "hot" not in keys
    assert after["validation"]["ok"] is True
    assert after["validation"]["weight_share_total"] == "1.0000"
    assert after["template"]["slots"][0]["count"]["target"] == 6
    assert after["version"] == "v0002"


def test_a_sum_that_misses_one_is_refused_with_numbers(client: TestClient) -> None:
    template = _template(client)["template"]
    original = Decimal(template["slots"][0]["weight_share"])
    template["slots"][0]["weight_share"] = "0.5000"
    response = client.put("/api/rules/templates/buffet", json={"template": template})
    assert response.status_code == 422
    finding = next(
        item
        for item in response.json()["error"]["findings"]
        if item["code"] == "WEIGHT_SHARE_SUM"
    )
    assert Decimal(finding["payload"]["total"]) == Decimal("1.5000") - original
    assert Decimal(finding["payload"]["delta"]) == Decimal("0.5000") - original
    assert _template(client)["version"] == "v0001"


def test_a_filter_that_selects_nothing_is_reported_before_saving(client: TestClient) -> None:
    """Пустой обязательный слот виден в редакторе, а не всплывает сюрпризом в смете.

    Сохранение он при этом не блокирует: размер пула зависит от версии каталога, и
    переимпорт сделал бы уже сохранённый шаблон несохраняемым. Кнопку гасит UI.
    """
    body = _template(client)
    template = body["template"]
    template["slots"][0]["filters"]["submenus"] = ["Такого подменю нет"]
    draft = client.post("/api/rules/templates/buffet/validate", json={"template": template})
    assert draft.status_code == 200
    assert draft.json()["validation"]["ok"] is False
    assert "SLOT_POOL_EMPTY" in {
        finding["code"] for finding in draft.json()["validation"]["findings"]
    }


def test_validate_does_not_save(client: TestClient) -> None:
    template = _template(client)["template"]
    template["default_grams_per_guest"] = "1500"
    client.post("/api/rules/templates/buffet/validate", json={"template": template})
    assert _template(client)["template"]["default_grams_per_guest"] == "900"
    assert _template(client)["version"] == "v0001"


def test_the_path_decides_which_format_is_written(client: TestClient) -> None:
    """Скопированный YAML с чужим `format:` не должен записать фуршет в банкет."""
    text = _template(client, "buffet")["yaml"]
    response = client.put("/api/rules/templates/banquet", json={"yaml": text})
    assert response.status_code == 200
    assert _template(client, "banquet")["template"]["format"] == "banquet"
    assert [slot["key"] for slot in _template(client, "banquet")["template"]["slots"]] == [
        slot["key"] for slot in _template(client, "buffet")["template"]["slots"]
    ]


def test_an_unknown_format_uses_the_same_error_envelope(client: TestClient) -> None:
    """Ошибка валидации самого запроса не должна приходить в форме, отличной от остальных."""
    response = client.get("/api/rules/templates/пикник")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "REQUEST_INVALID"


def test_malformed_template_is_reported_not_crashed(client: TestClient) -> None:
    response = client.put("/api/rules/templates/buffet", json={"template": {"slots": "нет"}})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "TEMPLATE_MALFORMED"
    assert "slots" in error["message"]


def test_saving_untouched_yaml_invents_no_version(client: TestClient) -> None:
    """YAML пишет `0.10` как `0.1`, и сравнение по строке приняло бы это за правку."""
    text = client.get("/api/rules").json()["yaml"]
    saved = client.put("/api/rules", json={"yaml": text, "author": "менеджер"}).json()
    assert saved == {"version": "v0001", "created": False, "changed": []}


def test_rules_open_before_anything_was_seeded(catalog: Engine) -> None:
    """Пустое хранилище — не пустой экран: страница показывает нормы по умолчанию,
    а первое сохранение становится версией v0001."""
    app.dependency_overrides[get_engine] = lambda: catalog
    with TestClient(app) as fresh:
        body = fresh.get("/api/rules").json()
        assert body["version"] is None
        assert body["rules"]["money"]["commission_percent"] == "0"
        assert fresh.get("/api/rules/templates").json()["version"] is None

        rules = body["rules"]
        rules["money"]["commission_percent"] = "15"
        saved = fresh.put("/api/rules", json={"rules": rules, "author": "менеджер"}).json()
        assert saved["version"] == "v0001"
        assert fresh.get("/api/rules").json()["rules"]["money"]["commission_percent"] == "15"
    app.dependency_overrides.clear()
