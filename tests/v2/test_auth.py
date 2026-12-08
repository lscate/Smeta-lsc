"""Publication: Mini App signature + allow list, the bot by service token."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from v2.api.auth import telegram_user
from v2.api.deps import get_settings
from v2.api.main import app
from v2.bot.main import V2TelegramBot
from v2.config import Settings

TOKEN = "123:ABC"


def _init_data(user_id: int, token: str = TOKEN, issued: int | None = None) -> str:
    pairs = {"auth_date": str(issued or int(time.time())), "query_id": "q",
             "user": json.dumps({"id": user_id, "first_name": "A"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


def test_signature_age_and_forgery() -> None:
    assert telegram_user(_init_data(7), TOKEN, 3600)["id"] == 7
    assert telegram_user(_init_data(7, token="999:XYZ"), TOKEN, 3600) is None
    assert telegram_user(_init_data(7, issued=int(time.time()) - 7200), TOKEN, 3600) is None
    assert telegram_user(_init_data(7).replace("q", "z"), TOKEN, 3600) is None


def test_api_requires_allowed_user_or_service_token() -> None:
    settings = Settings(V2_AUTH_REQUIRED=True, V2_BOT_TOKEN=TOKEN, V2_ALLOWED_TG_IDS="7, 8",
                        V2_SERVICE_TOKEN="s3cret")
    app.dependency_overrides[get_settings] = lambda: settings
    try:
        client = TestClient(app)
        path = "/api/estimates/999999"
        assert client.get("/api/health").status_code == 200
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"X-Telegram-Init-Data": _init_data(9)}).status_code == 403
        assert client.get(path, headers={"X-Service-Token": "wrong"}).status_code == 401
        # Past authentication: the estimate simply does not exist.
        assert client.get(path, headers={"X-Telegram-Init-Data": _init_data(8)}).status_code == 404
        assert client.get(path, headers={"X-Service-Token": "s3cret"}).status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_allowed_ids_are_parsed_from_env_text() -> None:
    assert Settings(V2_ALLOWED_TG_IDS="1, 2;3,,x").allowed_ids == {1, 2, 3}


def test_web_button_is_a_mini_app_only_over_https() -> None:
    https = V2TelegramBot(None, None, None, "https://c.nio.design/")  # type: ignore[arg-type]
    http = V2TelegramBot(None, None, None, "http://127.0.0.1:5173")  # type: ignore[arg-type]
    assert https._web_button("x", "/estimates/1").web_app.url == "https://c.nio.design/estimates/1"
    assert http._web_button("x", "/estimates/1").url == "http://127.0.0.1:5173/estimates/1"
