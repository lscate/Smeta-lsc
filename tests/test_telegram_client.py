from aiogram.client.session.aiohttp import AiohttpSession

from catering_bot.config import Settings
from catering_bot.telegram_client import create_telegram_bot


def test_proxy_address_without_scheme_is_normalized():
    settings = Settings(
        _env_file=None,
        tg_bot_token="123456:TEST_TOKEN",
        tg_proxy_url="109.69.58.176:10969",
    )

    assert settings.effective_tg_proxy_url == "http://109.69.58.176:10969"


def test_telegram_bot_uses_optional_proxy():
    settings = Settings(
        _env_file=None,
        tg_bot_token="123456:TEST_TOKEN",
        tg_proxy_url="http://109.69.58.176:10969",
    )
    bot = create_telegram_bot(settings)

    assert isinstance(bot.session, AiohttpSession)
    assert bot.session.proxy == "http://109.69.58.176:10969"


def test_telegram_bot_works_without_proxy():
    settings = Settings(_env_file=None, tg_bot_token="123456:TEST_TOKEN")
    bot = create_telegram_bot(settings)

    assert isinstance(bot.session, AiohttpSession)
    assert bot.session.proxy is None
