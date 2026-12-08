"""Who may call the API once it is published: Telegram Mini App users from the allow list,
and our own bot process with the service token.

Off by default (`V2_AUTH_REQUIRED=false`): local development and the tests talk to the
API on loopback. On the server nginx publishes it, so every request comes from
127.0.0.1 and the address proves nothing — only the signature does.

Mini App check, per https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app:
secret = HMAC_SHA256(key="WebAppData", msg=bot_token); the `hash` field must equal
HMAC_SHA256(key=secret, msg="\\n".join(sorted "k=v" pairs without hash)).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Annotated
from urllib.parse import parse_qsl

from fastapi import Depends, HTTPException, Request

from v2.api.deps import get_settings
from v2.config import Settings

INIT_DATA_HEADER = "X-Telegram-Init-Data"
SERVICE_HEADER = "X-Service-Token"


def telegram_user(init_data: str, bot_token: str, max_age: int, now: float | None = None) -> dict | None:
    """The signed user of Mini App `initData`, or `None` when the data is forged or stale."""
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received = pairs.pop("hash", "")
    if not received or not bot_token:
        return None
    check = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        issued = int(pairs.get("auth_date", "0"))
        user = json.loads(pairs.get("user", "null"))
    except ValueError:
        return None
    if not isinstance(user, dict) or (now or time.time()) - issued > max_age:
        return None
    return user


def require_user(request: Request, settings: Annotated[Settings, Depends(get_settings)]) -> None:
    if not settings.auth_required:
        return
    token = request.headers.get(SERVICE_HEADER, "")
    if settings.service_token and hmac.compare_digest(token, settings.service_token):
        return
    user = telegram_user(request.headers.get(INIT_DATA_HEADER, ""), settings.bot_token,
                         settings.init_data_max_age)
    if user is None:
        raise HTTPException(401, detail={"code": "AUTH_REQUIRED",
                                         "message": "Откройте приложение из Telegram-бота"})
    if int(user.get("id", 0)) not in settings.allowed_ids:
        raise HTTPException(403, detail={"code": "AUTH_FORBIDDEN",
                                         "message": "Нет доступа. Попросите добавить ваш Telegram ID"})
