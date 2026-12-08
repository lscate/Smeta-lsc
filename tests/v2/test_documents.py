"""КП, смета XLSX и договор из сметы v2 — генераторами v1 через `adapters.documents`."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import Engine

from v2.adapters.documents import _v1_kind, v1_estimate
from v2.api.deps import get_engine
from v2.api.main import app
from v2.api.routers.chat import ChatIntentOperation, _resolve, _Unresolved
from v2.bot.main import V2TelegramBot
from v2.bot.store import BotStore

BRIEF = {"guests": 50, "formats": ["buffet"], "budget_per_guest": "5000", "grams_per_guest": "700"}
DEAL = {"client_name": "Анна Иванова", "client_name_genitive": "Анны Ивановой",
        "client_phone": "+7 900 000-00-00", "event_date": "2026-10-25",
        "start_time": "18:00", "end_time": "23:00"}
PASSPORT = {"last_name": "Иванова", "first_name": "Анна", "patronymic": "Петровна",
            "series": "4510", "number": "123456", "issued_by": "ОВД района",
            "issue_date": "2010-05-12", "department_code": "770-001",
            "birth_date": "1990-03-04", "birth_place": "г. Москва", "registration_address": None}


@pytest.fixture
def client(catalog_with_rules: Engine) -> Iterator[TestClient]:
    app.dependency_overrides[get_engine] = lambda: catalog_with_rules
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def estimate_id(client: TestClient) -> int:
    created = client.post("/api/estimates", json={"brief": BRIEF}).json()
    response = client.post(f"/api/estimates/{created['id']}/proposals/apply", json={"edits": [
        {"action": "set_deal", "deal": DEAL},
        {"action": "set_address", "address": "Москва, Тверская, 1"}]})
    assert response.status_code == 200, response.text
    return created["id"]


def test_deal_is_kept_on_the_estimate_and_validated(client: TestClient, estimate_id: int) -> None:
    result = client.get(f"/api/estimates/{estimate_id}").json()["result"]
    assert result["deal"] == DEAL
    bad = client.post(f"/api/estimates/{estimate_id}/proposals/apply", json={"edits": [
        {"action": "set_deal", "deal": {"event_date": "25 октября"}}]})
    assert bad.status_code == 422


def test_v1_documents_are_rendered_from_the_v2_estimate(client: TestClient, estimate_id: int) -> None:
    xlsx = client.get(f"/api/estimates/{estimate_id}/export/xlsx")
    assert xlsx.status_code == 200 and "filename*=UTF-8''" in xlsx.headers["content-disposition"]
    sheet = load_workbook(BytesIO(xlsx.content)).active
    assert sheet["B1"].value == "Анна Иванова" and sheet["B6"].value == 50
    for kind in ("kp_photo", "kp_plain"):
        pdf = client.get(f"/api/estimates/{estimate_id}/export/{kind}")
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert client.get(f"/api/estimates/{estimate_id}/export/nope").status_code == 404


@pytest.mark.skipif(not shutil.which("wkhtmltopdf"), reason="wkhtmltopdf не установлен")
def test_contract_is_rendered_from_a_confirmed_passport(client: TestClient, estimate_id: int) -> None:
    response = client.post(f"/api/estimates/{estimate_id}/contract", json={"passport": PASSPORT})
    assert response.status_code == 200, response.text
    assert response.content.startswith(b"%PDF")


def test_kinds_map_to_the_blocks_of_v1_documents(client: TestClient, estimate_id: int) -> None:
    estimate = client.get(f"/api/estimates/{estimate_id}").json()
    source = v1_estimate(estimate)
    assert source.order.guest_count == 50 and source.order.venue_address == "Москва, Тверская, 1"
    assert source.order.card_client_name == "Анны Ивановой"
    assert source.total == sum(line.total for line in source.lines)
    assert _v1_kind({"kind": "service", "slot_key": "@staff"}) == "staff"
    assert _v1_kind({"kind": "service", "slot_key": "@service"}) == "equipment"
    assert _v1_kind({"kind": "animation"}) == "menu"


def test_chat_deal_fields_are_checked_in_code() -> None:
    estimate = {"brief": {"guests": 50}, "result": {"guests": 50, "lines": []}}
    edit = _resolve(ChatIntentOperation(action="set_deal", client_name="Анна", event_date="2026-10-25",
                                        start_time="18:00"), estimate, {}, engine=None)  # type: ignore[arg-type]
    assert edit == {"action": "set_deal", "deal": {"client_name": "Анна", "event_date": "2026-10-25",
                                                   "start_time": "18:00"}}
    with pytest.raises(_Unresolved):
        _resolve(ChatIntentOperation(action="set_deal", event_date="завтра"), estimate, {}, engine=None)  # type: ignore[arg-type]


def test_bot_keeps_the_passport_only_until_the_contract(tmp_path) -> None:
    store = BotStore(tmp_path / "bot.sqlite3")
    store.save(1, mode="passport", passport=PASSPORT)
    assert store.get(1)["passport"] == PASSPORT
    store.save(1, passport=None)
    assert store.get(1)["passport"] is None
    summary = V2TelegramBot.passport_summary(PASSPORT)
    assert "Иванова Анна Петровна" in summary and "12.05.2010" in summary
    assert V2TelegramBot._deal_line(DEAL) == "Клиент: Анна Иванова · +7 900 000-00-00 · 25.10.2026 18:00–23:00"


def test_passport_photos_go_to_the_vision_model() -> None:
    from v2.config import Settings

    settings = Settings(YANDEX_FOLDER_ID="b1g", LLM_MODEL="aliceai-llm", LLM_VISION_MODEL="qwen3.6-35b-a3b")
    vision = settings.model_copy(update={"llm_model": settings.llm_vision_model})
    assert settings.model_id == "gpt://b1g/aliceai-llm/latest"
    assert vision.model_id == "gpt://b1g/qwen3.6-35b-a3b/latest"
