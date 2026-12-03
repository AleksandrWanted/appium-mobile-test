"""Фикстуры Appium-сервера."""
from __future__ import annotations

import pytest

from config.config import AppConfig
from fixtures.config_fixtures import app_config
from src.driver.appium_server import ManagedAppiumServer


@pytest.fixture(scope="session")
def appium_server(app_config: AppConfig):
    """Session-фикстура: гарантирует, что Appium-сервер запущен.

    Если {remote_url}/status уже отвечает (проба по полному remote_url, вместе
    с base path и Bearer-токеном из access_token/ACCESS_TOKEN) — сервер
    внешний (ферма, ручной запуск, CI-entrypoint), фикстура ничего не поднимает
    и teardown его не трогает.
    Для локального remote_url (127.0.0.1/localhost), если сервер не отвечает,
    запускает собственный процесс `appium server` и останавливает после сессии.
    Для удалённого хоста (ферма) свой сервер не поднимается: недоступность
    падает с ошибкой, ссылающейся на remote_url.
    """
    manager = ManagedAppiumServer(
        base_url=app_config.remote_url,
        token=app_config.access_token,
        session_override=app_config.server_session_override,
        log_level=app_config.server_log_level,
    )
    started = manager.ensure_running()
    yield manager
    if started:
        manager.stop()
