"""Фабрика создания Appium-драйвера по конфигу."""
from __future__ import annotations

import json
import logging

from appium import webdriver
from appium.options.android import UiAutomator2Options
from appium.options.ios import XCUITestOptions
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.client_config import AuthType

from appium.webdriver.webdriver import AppiumClientConfig, AppiumConnection
from config.config import AppConfig

log = logging.getLogger(__name__)


class _LoggingAppiumConnection(AppiumConnection):
    """Транспорт с полным логированием запросов/ответов для разбора 401 на ферме.

    Перехватывает _request: до и после вызова родительского метода пишет в лог
    метод, URL, заголовки (Authorization маскируется до первых/последних 4
    символов), тело запроса и ответ (статус, тело). Включается через
    APPIUM_DEBUG_HTTP=true — на проде-прогоне лишний вывод не нужен.
    """

    def _request(self, method, url, body=None):  # noqa: ANN001, ANN202 — сигнатура родителя
        # Извлекаем заголовки, которые реально уйдут в запрос — те же,
        # что собирает родительский _request (base + auth).
        headers: dict = {}
        try:
            from urllib.parse import urlparse

            from selenium.webdriver.remote.remote_connection import RemoteConnection

            headers = RemoteConnection.get_remote_connection_headers(
                urlparse(url), self._client_config.keep_alive
            )
            auth = self._client_config.get_auth_header()
            if auth:
                headers.update(auth)
        except Exception:  # noqa: BLE001 — логирование не должно ломать запрос
            headers = {}

        def _mask(h: dict) -> dict:
            out = {}
            for k, v in h.items():
                if k.lower() == "authorization" and isinstance(v, str):
                    # Bearer <token> → Bearer …xyzw (секрет целиком не печатаем)
                    parts = v.split(" ", 1)
                    out[k] = (
                        f"{parts[0]} …{parts[1][-4:]}" if len(parts) == 2 and len(parts[1]) > 12
                        else "<masked>"
                    )
                else:
                    out[k] = v
            return out

        log.info("HTTP → %s %s", method, url)
        log.info("HTTP → headers: %s", _mask(headers))
        if body:
            log.info("HTTP → body: %s", body if isinstance(body, str) else str(body)[:2000])

        # Родитель при HTTP-статусе >= 400 возвращаем dict вместо объекта с
        # .status/.data (case-handler'ы selenium) — разбираем оба вида.
        response = super()._request(method, url, body=body)

        if isinstance(response, dict):
            log.info("HTTP ← status: %s", response.get("status"))
            log.info("HTTP ← body: %s", str(response.get("value"))[:2000])
        else:
            log.info("HTTP ← status: %s", response.status)
            try:
                log.info("HTTP ← body: %s", response.data.decode("utf-8", errors="replace")[:2000])
            except Exception:  # noqa: BLE001
                log.info("HTTP ← body: <не удалось декодировать>")
        return response


def _to_options(cfg: AppConfig):
    if cfg.platform == "android":
        opts = UiAutomator2Options()
        opts.platform_version = cfg.platform_version
        opts.device_name = cfg.device_name
        if cfg.udid:
            opts.udid = cfg.udid
    elif cfg.platform == "ios":
        opts = XCUITestOptions()
        opts.platform_version = cfg.platform_version
        opts.device_name = cfg.device_name
        if cfg.udid:
            opts.udid = cfg.udid
        # iOS: авто-принятие нативных alert через WDA (аналог гранта на Android).
        if cfg.auto_grant_permissions:
            opts.auto_accept_alerts = True
    else:
        raise ValueError(f"Неподдерживаемая платформа: {cfg.platform}")

    opts.app = cfg.app
    opts.no_reset = cfg.no_reset
    opts.full_reset = cfg.full_reset
    # Android: Appium выдаёт RUNTIME-разрешения через pm grant — системный
    # диалог «Разрешить…» (например, уведомления при первом запуске) не появится.
    if cfg.platform == "android" and cfg.auto_grant_permissions:
        opts.auto_grant_permissions = True
    opts.set_capability("newCommandTimeout", cfg.new_command_timeout)
    return opts


def create_driver(cfg: AppConfig):
    """Создаёт и возвращает driver, подключённый к Appium-серверу.

    Если cfg.access_token задан — во все HTTP-запросы сессии добавляется
    «Authorization: Bearer <token>» (AppiumClientConfig, AuthType.BEARER):
    гейтвей/ферма пропускает команды только с ним, без него /status может
    отвечать 401 — и сессия не создаётся.

    Если cfg.verify_tls=false — проверка TLS-сертификата сервера отключается
    (cert_reqs=CERT_NONE в urllib3-pool): нужно для гейтвеев с корпоративным
    или самоподписанным сертификатом, который клиент не может верифицировать
    (нет корневого CA в trust-store runner'а). По умолчанию проверка включена.
    Штатный механизм ClientConfig (ignore_certificates).
    """
    options = _to_options(cfg)
    client_config = AppiumClientConfig(
        remote_server_addr=cfg.remote_url,
        ignore_certificates=not cfg.verify_tls,
    )
    if cfg.access_token:
        client_config.auth_type = AuthType.BEARER
        client_config.token = cfg.access_token

    log.info(
        "create_driver: url=%s bearer=%s tls_verify=%s",
        cfg.remote_url,
        f"yes (len={len(cfg.access_token)})" if cfg.access_token else "NO — Authorization не будет отправлен",
        cfg.verify_tls,
    )
    # При debug_http=true создаём сессию через логирующий транспорт:
    # каждый HTTP-запрос и ответ попадёт в лог (Authorization маскируется).
    # Флаг берётся из конфига (YAML/переменная APPIUM_DEBUG_HTTP).
    executor: str | AppiumConnection = cfg.remote_url
    if cfg.debug_http:
        executor = _LoggingAppiumConnection(client_config=client_config)
    try:
        driver = webdriver.Remote(
            executor, options=options, client_config=client_config
        )
    except WebDriverException as exc:
        # 401 'Authorization Required' имел две неотличимые причины: заголовок
        # вообще не отправлялся (токен не доехал в переменные джобы) или был
        # отклонён фермой. Различаем их прямо в тексте ошибки, чтобы диагноз
        # читался в CI-отчёте без настройки логирования.
        hint = ""
        if not cfg.access_token:
            hint = (
                "\nПодсказка: access_token пуст — Authorization-заголовок НЕ отправлялся. "
                "Проверьте, что переменная ACCESS_TOKEN задана в CI/CD variables и доступна джобе "
                "(protected-переменные не выдаются на unprotected-ветках)."
            )
        else:
            hint = (
                f"\nПодсказка: Bearer-токен отправлялся (len={len(cfg.access_token)}), но сервер его отклонил. "
                "Проверьте срок действия токена и то, что гейтвей ожидает именно Bearer-auth."
            )
        raise WebDriverException(f"{exc.msg}{hint}") from exc
    return driver
