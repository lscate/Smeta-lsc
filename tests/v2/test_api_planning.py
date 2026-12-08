"""`/api/plan` — the contract the debug page binds to (06-api.md, «Планирование»)."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from v2.api.deps import get_engine
from v2.api.main import app

BRIEF = {
    "guests": 50,
    "formats": ["coffee_break"],
    "budget_per_guest": "3000",
    "grams_per_guest": "300",
    "city": "Москва",
}


@pytest.fixture
def client(catalog_with_rules: Engine) -> Iterator[TestClient]:
    app.dependency_overrides[get_engine] = lambda: catalog_with_rules
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_preview_returns_the_estimate_with_everything_that_explains_it(client: TestClient) -> None:
    body = client.post("/api/plan/preview", json={"brief": BRIEF, "seed": 42}).json()
    assert body["seed"] == 42
    assert body["targets"]["weight_target"] == "15000"
    assert {"lines", "slots", "diagnostics", "invariants", "trace", "item_names"} <= set(body)
    # Money leaves as strings: the browser formats it and never adds it up.
    assert isinstance(body["totals"]["cost"], str)
    line = next(line for line in body["lines"] if line["item_id"])
    assert str(line["item_id"]) in body["item_names"]
    assert Decimal(body["totals"]["grams_per_guest"]) == pytest.approx(Decimal("300"), rel=Decimal("0.1"))


def test_preview_saves_nothing_and_repeats_itself(client: TestClient) -> None:
    first = client.post("/api/plan/preview", json={"brief": BRIEF, "seed": 5}).json()
    second = client.post("/api/plan/preview", json={"brief": BRIEF, "seed": 5}).json()
    assert first["fingerprint"] == second["fingerprint"]


def test_the_trace_can_be_left_out(client: TestClient) -> None:
    body = client.post("/api/plan/preview", json={"brief": BRIEF, "include_trace": False}).json()
    assert body["trace"] == [] and body["lines"]


def test_an_unfinished_brief_is_422_with_what_is_missing(client: TestClient) -> None:
    response = client.post("/api/plan/preview", json={"brief": {"formats": ["buffet"]}})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "BRIEF_INCOMPLETE"
    assert error["missing"] == ["guests", "budget"]  # the city defaults to Moscow


def test_an_unknown_rules_version_is_404(client: TestClient) -> None:
    response = client.post("/api/plan/preview", json={"brief": BRIEF, "rules_version": "v0999"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RULES_VERSION_NOT_FOUND"


def test_feasibility_answers_before_any_dish_is_chosen(client: TestClient) -> None:
    body = client.post("/api/plan/feasibility", json={"brief": BRIEF}).json()
    assert body["feasibility"]["verdict"] in {"lean", "normal", "premium", "excess", "infeasible"}
    # The pool of this template's slots, not the catalog pool of 04, раздел 3 (2,1750):
    # without the toppings (butter, honey, jam) 13 mid-priced rows left the cold slot.
    assert body["feasibility"]["stages"][0]["percentiles"]["p05"] == "1.8750"
    assert any(line["slot_key"] == "@staff" for line in body["reserve"])
    assert "lines" not in body


def test_grid_returns_compact_target_centered_cells(client: TestClient) -> None:
    response = client.post(
        "/api/plan/grid",
        json={
            "formats": ["buffet"],
            "guests": [50],
            "budgets_per_guest": ["5000"],
            "grams_per_guest": {"buffet": ["500"]},
            "seeds": [7],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["summary"] == {"centered": 1}
    assert len(body["cells"]) == 1
    cell = body["cells"][0]
    assert cell["format"] == "buffet"
    assert abs(Decimal(cell["budget_deviation"])) <= Decimal("0.03")
    assert abs(Decimal(cell["weight_deviation"])) <= Decimal("0.03")
    assert "fingerprint" in cell and "diagnostics" in cell
