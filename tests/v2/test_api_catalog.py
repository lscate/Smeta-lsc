"""`/api/catalog` — the contract the Vue page binds to (06-api.md)."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from v2.api.deps import get_engine
from v2.api.main import app


@pytest.fixture
def client(catalog: Engine) -> Iterator[TestClient]:
    app.dependency_overrides[get_engine] = lambda: catalog
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_health(client: TestClient) -> None:
    assert client.get("/api/health").json()["status"] == "ok"


def test_items_are_paginated(client: TestClient) -> None:
    body = client.get("/api/catalog/items", params={"per_page": 25, "page": 2}).json()
    assert body["meta"] == {"page": 2, "per_page": 25, "total": 1100, "pages": 44}
    assert len(body["items"]) == 25


def test_money_leaves_as_a_string(client: TestClient) -> None:
    """JS must never see 1184.9999999999998 where the catalog says 1 185 ₽."""
    item = client.get("/api/catalog/items/11").json()
    assert item["price"] == "1185"
    assert isinstance(item["specific_price"], str | type(None))


def test_specific_price_is_the_exact_quotient(client: TestClient) -> None:
    item = client.get("/api/catalog/items/182").json()
    assert item["specific_price"] == "285.0000"
    assert Decimal(item["price"]) / Decimal(item["output"]) == Decimal(item["specific_price"])


def test_sorting_by_specific_price(client: TestClient) -> None:
    body = client.get(
        "/api/catalog/items", params={"sort": "specific_price", "order": "desc", "per_page": 25}
    ).json()
    assert body["items"][0]["id"] == 182
    values = [Decimal(item["specific_price"]) for item in body["items"]]
    assert values == sorted(values, reverse=True)


def test_filters_are_combined(client: TestClient) -> None:
    body = client.get(
        "/api/catalog/items",
        params={"event": "Кофе-пауза", "kind": "food", "specific_max": "4", "per_page": 100},
    ).json()
    assert body["meta"]["total"] > 0
    for item in body["items"]:
        assert "Кофе-пауза" in item["events"]
        assert item["kind"] == "food"
        assert Decimal(item["specific_price"]) <= 4


def test_bad_number_is_a_422_with_a_code(client: TestClient) -> None:
    response = client.get("/api/catalog/items", params={"specific_max": "много"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "BAD_NUMBER"


def test_missing_item_is_a_404_with_a_code(client: TestClient) -> None:
    response = client.get("/api/catalog/items/999999")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ITEM_NOT_FOUND"


def test_toggle_turns_a_row_off_and_back(client: TestClient) -> None:
    off = client.patch(
        "/api/catalog/items/300", json={"auto_selectable": False, "reason": "Не сезон"}
    ).json()
    assert off["auto_selectable"] is False and off["auto_block_reason"] == "Не сезон"
    back = client.patch("/api/catalog/items/300", json={"auto_selectable": None}).json()
    assert back["auto_selectable"] is True and back["auto_block_code"] is None


def test_blocked_row_carries_its_reason(client: TestClient) -> None:
    item = client.get("/api/catalog/items/251").json()
    assert item["auto_selectable"] is False
    assert item["auto_block_code"] == "sea_urchin"
    assert item["auto_block_reason"]


def test_on_request_group_is_visible_without_blocking(client: TestClient) -> None:
    """Row 619 is a garnish that also carries «(veg)» — both groups, and no block.

    This is the case the stop list is built around: had membership been «first group
    wins», a request for a garnish could return nothing.
    """
    item = client.get("/api/catalog/items/619").json()
    assert sorted(item["on_request_groups"]) == ["garnish", "vegetarian"]
    assert item["auto_selectable"] is True
    assert item["auto_block_code"] is None


def test_bulk_toggle_by_the_current_filter(client: TestClient) -> None:
    response = client.post(
        "/api/catalog/items/bulk-toggle",
        params={"submenu": "Гарниры"},
        json={"auto_selectable": False, "expected_count": 16},
    )
    assert response.json() == {"affected": 16}
    listing = client.get(
        "/api/catalog/items", params={"submenu": "Гарниры", "per_page": 25}
    ).json()
    assert all(item["auto_selectable"] is False for item in listing["items"])


def test_bulk_toggle_refuses_when_the_filter_moved(client: TestClient) -> None:
    """The manager confirmed a number; the server must not silently touch another set."""
    response = client.post(
        "/api/catalog/items/bulk-toggle",
        params={"submenu": "Гарниры"},
        json={"auto_selectable": False, "expected_count": 3},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "FILTER_CHANGED"
    assert response.json()["error"]["matched"] == 16


def test_stats_returns_pools_and_the_current_filter(client: TestClient) -> None:
    body = client.get("/api/catalog/stats", params={"event": "Кофе-пауза", "kind": "food"}).json()
    pools = {pool["pool"]: pool for pool in body["pools"]}
    assert pools["Фуршет"]["count"] == 514
    assert pools["Фуршет"]["percentiles"]["50"] == "6.0000"
    assert body["current"]["count"] == 87
    assert body["matched"] == 87
    assert sum(int(bucket["count"]) for bucket in body["current"]["histogram"]) == 87
    assert body["catalog_version"] == "v0001"


def test_facets_feed_the_filter_panel(client: TestClient) -> None:
    body = client.get("/api/catalog/facets").json()
    assert "Фуршет" in body["events"]
    assert "food" in body["kinds"]
    assert "vegan" in body["proteins"]
