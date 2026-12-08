"""Фабрика создания Appium-драйвера по конфигу."""
from __future__ import annotations

import logging
import re

from appium import webdriver
from appium.options.android import UiAutomator2Options
from appium.options.ios import XCUITestOptions
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.client_config import AuthType

from appium.webdriver.webdriver import AppiumClientConfig, AppiumConnection
from config.config import AppConfig

# Логгер используется только в _LoggingAppiumConnection (debug_http=true).
log = logging.getLogger(__name__)


class _LoggingAppiumConnection(AppiumConnection):
    """Транспорт с полным логированием запросов/ответов для разбора 401 на ферме.

    Перехватывает _request: до и после вызова родительского метода пишет в лог
    метод, URL, заголовки (Authorization маскируется), тело запроса (токен
    «stk:accessToken» маскируется) и ответ (статус, тело). Включается через
    debug_http в конфиге — на обычном прогоне лишнего вывода нет.
    """

    def _request(self, method, url, body=None):  # noqa: ANN001, ANN202 — сигнатура родителя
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

        def _mask_body(b) -> str:
            s = b if isinstance(b, str) else str(b)
            # Токен фермы в теле (/session) не печатаем целиком — только хвост
            s = re.sub(
                r'("stk:accessToken"\s*:\s*")([^"]+)(")',
                lambda m: f"{m.group(1)}<masked …{m.group(2)[-4:]}>{m.group(3)}",
                s,
            )
            return s[:2000]

        log.info("HTTP → %s %s", method, url)
        log.info("HTTP → headers: %s", _mask(headers))
        if body:
            log.info("HTTP → body: %s", _mask_body(body))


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

    # app_package+app_activity (запуск установленного приложения) или app
    # (установка APK). Оба сразу — ошибка конфигурации.
    if cfg.app and (cfg.app_package or cfg.app_activity):
        raise ValueError(
            "Заданы и app, и app_package/app_activity — выберите один режим: "
            "установка APK (app) или запуск установленного приложения "
            "(app_package + app_activity)"
        )
    if cfg.app:
        opts.app = cfg.app
    elif cfg.platform == "android":
        if not (cfg.app_package and cfg.app_activity):
            raise ValueError(
                "Установлен режим запуска без APK: нужны ОБА поля "
                "app_package и app_activity (заданы: "
                f"app_package={cfg.app_package!r}, app_activity={cfg.app_activity!r})"
            )
        opts.set_capability("appPackage", cfg.app_package)
        opts.set_capability("appActivity", cfg.app_activity)
    else:
        raise ValueError(
            "Не задан ни app, ни app_package/app_activity — нечего запускать"
        )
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

    Если cfg.access_token задан — capability «stk:accessToken» добавляется
    в alwaysMatch POST /session: так требует гейтвей фермы stk.mts-corp.ru
    (инструкция) — токен передаётся В ТЕЛЕ запроса.

    Если cfg.verify_tls=false — проверка TLS-сертификата сервера отключается
    (cert_reqs=CERT_NONE в urllib3-pool): нужно для гейтвеев с корпоративным
    или самоподписанным сертификатом, который клиент не может верифицировать
    (нет корневого CA в trust-store runner'а). По умолчанию проверка включена.
    Штатный механизм ClientConfig (ignore_certificates).
    """
    options = _to_options(cfg)
    if cfg.access_token:
        # Токен фермы — как capability сенсорного префикса stk: (обычный
        # vendor-префикс W3C): попадёт в capabilities запроса /session.
        options.set_capability("stk:accessToken", cfg.access_token)
    client_config = AppiumClientConfig(
        remote_server_addr=cfg.remote_url,
        ignore_certificates=not cfg.verify_tls,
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
        # Подсказка про токен — только для реальных авторизационных отказов
        # (401). Прочие ошибки сессии (например, «app does not exist» от
        # фермы) не должны приписывать причину токену.
        auth_failure = "Authorization Required" in (exc.msg or "") or "401" in (exc.msg or "")
        hint = ""
        if auth_failure and not cfg.access_token:
            hint = (
                "\nПодсказка: access_token пуст — capability stk:accessToken НЕ отправлялась. "
                "Проверьте, что переменная ACCESS_TOKEN задана в CI/CD variables и доступна джобе "
                "(protected-переменные не выдаются на unprotected-ветках)."
            )
        else:
            if auth_failure:
                hint = (
                    f"\nПодсказка: capability stk:accessToken отправлялась (len={len(cfg.access_token)}), "
                    "но сервер её отклонил. Проверьте срок действия ISSO-токена и его права на "
                    "appium-inspector-proxy для этого девайса."
                )
        if hint:
            raise WebDriverException(f"{exc.msg}{hint}") from exc
        raise
    return driver
