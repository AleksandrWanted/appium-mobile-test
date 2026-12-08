"""Загрузка и валидация конфигурации запуска.

Конфиг выбирается через переменную окружения APP_CONFIG
(например: android.local, ios.local). По умолчанию — android.local.

Отдельные поля можно переопределить переменными APPIUM_<ПОЛЕ>
(APPIUM_UDID, APPIUM_REMOTE_URL, ...) — удобно для CI/облачных запусков,
не трогая YAML-профили. Приоритет: APPIUM_* > YAML > дефолты AppConfig.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel

# YAML-профили лежат в configs/ рядом с python-пакетом config/ (модуль config.py)
CONFIG_DIR = Path(__file__).parent.parent / "configs"

log = logging.getLogger(__name__)


class AppConfig(BaseModel):
    """Типизированная модель конфигурации Appium-сессии."""

    platform: Literal["android", "ios"]
    # Путь к сборке (APK/IPA — устанавливается при создании сессии) ИЛИ
    # app_package+app_activity (Android: приложение уже установлено, только
    # запускается — так работает ферма stk.mts-corp.ru: APK там не загружается,
    # и путь должен существовать на ФС самого Appium-сервера фермы).
    app: str = ""
    platform_version: str = ""
    device_name: str = ""
    udid: str | None = None
    remote_url: str = "http://127.0.0.1:4723"
    # Токен для фермы stk.mts-corp.ru (appium-inspector-proxy): прокси читает
    # его из capability «stk:accessToken» тела POST /session (см. инструкцию хаба).
    # Пустая строка — не отправлять.
    # Берётся из переменной ACCESS_TOKEN (генерит CI из ISSO); в YAML не заносится —
    # секрет, в git не хранится.
    access_token: str = ""
    # Пакет и стартовая активность приложения (Android). Заданы вместе с
    # app: пустым — сессия запускает УЖЕ УСТАНОВЛЕННОЕ приложение
    # (appActivity задаётся как полное имя: ru.mts.mvats.ui.splash.SplashActivity),
    # вместо установки APK из app. Так требует ферма stk.mts-corp.ru.
    app_package: str = ""
    app_activity: str = ""
    # Проверка TLS-сертификата сервера (гейтвея фермы). true — проверять
    # (дефолт, безопасно); false — отключить для гейтвеев с корпоративным/
    # самоподписанным сертификатом, который не верифицируется окружением
    # runner'а (cert_reqs=CERT_NONE в urllib3-pool). Управляется через
    # YAML (verify_tls: false) или env APPIUM_VERIFY_TLS.
    verify_tls: bool = True
    # Полное HTTP-логирование Appium-сессии: каждый запрос (метод, URL,
    # заголовки — Authorization маскируется) и ответ (статус, тело) — в лог.
    # Для разбора отказов фермы (401 и пр.). Разбирается в factory.py.
    # Управляется через YAML (debug_http: true) или env APPIUM_DEBUG_HTTP.
    debug_http: bool = False
    # Доп. возможности, общие для обеих платформ
    no_reset: bool = True
    full_reset: bool = False
    new_command_timeout: int = 300
    # Базовый таймаут ожиданий page objects, c (PageContext.timeout):
    # WebDriverWait в страницах, локальные заглушки в тестах.
    default_timeout: int = 10
    # Предотвращать системные permission-диалоги: Appium сам выдаёт все
    # RUNTIME-разрешения (Android — pm grant при установке APK + прямой грант
    # в фикстуре; iOS — autoAcceptAlerts: WDA тапает «Разрешить»/Allow на
    # нативном alert). Диалог не появится ни при первом запуске, ни после
    # рестартов. Выключить имеет смысл только тестам, которые проверяют сами
    # диалоги, — закрыть показанный тогда можно pages.common.grant_permissions().
    auto_grant_permissions: bool = False
    # Параметры сервера `appium server`, поднимаемого фикстурой
    # (на внешний сервер из remote_url не влияют). session_override:
    # при новом createSession убивать зависшую сессию того же клиента —
    # лечит ошибки проксирования после прерванного прогона.
    server_session_override: bool = False
    server_log_level: str = "info"


def _env_overrides() -> dict[str, str]:
    """Переменные APPIUM_<ПОЛЕ> перебивают одноимённые поля YAML-конфига.

    Имена переменных строятся из полей AppConfig (APPIUM_UDID, APPIUM_REMOTE_URL
    и т.д.). Типы приводить не нужно — pydantic сам сделает '300' → int,
    'true' → bool при валидации модели.
    Исключение — ACCESS_TOKEN: внешний секрет фермы (генерит CI или задаёт
    пользователь), имя не в APPIUM_*-семействе. Поле access_token исключено
    из generic-цикла: фарм-токен задаётся только ACCESS_TOKEN, чтобы случайно
    заданная APPIUM-переменная не перекрыла настоящий секрет (молчаливое
    перекрытие — источник трудноотладываемых 401). Токен чистится от
    случайных кавычек/пробелов — частая ошибка при передаче секретов из
    CI-переменных и чтения из файлов.
    """
    overrides = {}
    for field in AppConfig.model_fields:
        if field == "access_token":
            continue  # задаётся только через ACCESS_TOKEN — см. docstring
        value = os.getenv(f"APPIUM_{field.upper()}")
        if value:
            overrides[field] = value
    token = os.getenv("ACCESS_TOKEN")
    if token:
        token = token.strip().strip("\"'").strip()
        overrides["access_token"] = token
    return overrides


def load_config(name: str | None = None) -> AppConfig:
    """Загружает YAML-конфиг по имени и валидирует через pydantic.

    Приоритет полей: переменные APPIUM_* > значения YAML > дефолты AppConfig.
    YAML-файл может отсутствовать — тогда конфиг собирается только из
    переменных окружения (удобно для CI/облачных запусков без профилей).
    """
    name = name or os.getenv("APP_CONFIG", "android.local")
    path = CONFIG_DIR / f"{name}.yaml"

    raw: dict = {}
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    raw.update(_env_overrides())
    if not raw:  # нет ни YAML, ни env-переменных — как раньше, понятная ошибка
        raise FileNotFoundError(f"Конфиг не найден: {path} (и APPIUM_* не заданы)")
    return AppConfig(**raw)
