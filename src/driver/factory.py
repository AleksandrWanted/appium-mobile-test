"""Фабрика создания Appium-драйвера по конфигу."""
from __future__ import annotations

import logging

from appium import webdriver
from appium.options.android import UiAutomator2Options
from appium.options.ios import XCUITestOptions
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.client_config import AuthType

from appium.webdriver.webdriver import AppiumClientConfig
from config.config import AppConfig

log = logging.getLogger(__name__)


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
    try:
        driver = webdriver.Remote(
            cfg.remote_url, options=options, client_config=client_config
        )
    except WebDriverException as exc:
        # 401 'Authorization Required' имел две неотличимые причины: заголовок
        # вообще не отправлялся (токен не доехал в переменные джобы) или был
        # отклонён фермой. В Norseитках diffа на bearer прямо в текст ошибки,
        # чтобы диагноз читался в CI-отчёте без настройки логирования.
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
