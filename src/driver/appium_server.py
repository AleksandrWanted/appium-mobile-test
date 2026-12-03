"""Управление Appium-сервером из фикстур pytest.

`ManagedAppiumServer.ensure_running()` проверяет доступность сервера по полному
remote_url (включая base path) и, если тот не отвечает, поднимает собственный
процесс `appium server` — но только когда remote_url указывает на локальную
машину. Внешний сервер (ручной запуск, CI-entrypoint, ферма) не помечается как
управляемый и не трогается при teardown; для удалённых хостов своё не поднимается —
недоступность падает сразу с честной ошибкой про remote_url.
"""
from __future__ import annotations

import logging
import shutil
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

log = logging.getLogger(__name__)

# Стандартный порт Appium; реальный берётся из remote_url конфига.
DEFAULT_PORT = 4723
# Хосты, для которых имеет смысл поднимать свой сервер локально.
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
# Сколько ждать готовности своего процесса.
STATUS_WAIT_TIMEOUT_S = 60
POLL_INTERVAL_S = 0.5

# Логи сервера, поднятого фикстурой; внешний сервер сюда не пишет.
LOG_DIR = Path("reports")


class AppiumServerError(RuntimeError):
    """Не удалось поднять локальный Appium-сервер."""


def is_appium_responsive(
    base_url: str,
    token: str = "",
    timeout: float = 2.0,
) -> bool:
    """True, если на {base_url}/status отвечает валидный сервер.

    base_url — полный адрес сервера с base path (например,
    http://farm:4444/wd/hub); /status клеится к нему целиком.
    token (если задан) отправляется как «Authorization: Bearer <token>» —
    так требуют гейтвеи/фермы; для локального Appium не нужен.
    """
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        resp = requests.get(
            f"{base_url.rstrip('/')}/status",
            headers=headers,
            timeout=timeout,
        )
    except requests.RequestException:
        return False
    return resp.ok


def _is_port_in_use(host: str, port: int) -> bool:
    """True, если TCP-порт чем-то занят (даже если это не Appium)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex((host, port)) == 0


def _wait_until_ready(base_url: str, timeout_s: float, token: str = "") -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if is_appium_responsive(base_url, token=token):
            return True
        time.sleep(POLL_INTERVAL_S)
    return False


class ManagedAppiumServer:
    """Appium-сервер: проба доступности, при нужде — локальный подъём.

    base_url передаётся целиком (scheme://host[:port][/base-path]) из remote_url
    конфига: проба /status ходит именно на него, путь не теряется (раньше
    urlparse выбрасывал base path, и ферма с /wd/hub не пробивалась).

    Гарантии: (1) сервер отвечает при выдаче driver'а, (2) поднятый нами
    процесс остановлен после сессии; внешний сервер (и ферма) не трогаются.
    Свой сервер поднимается только для локальных хостов (LOCAL_HOSTS).
    """

    def __init__(
        self,
        base_url: str,
        token: str = "",
        session_override: bool = False,
        log_level: str = "info",
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        parsed = urlparse(self.base_url)
        self.address = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or DEFAULT_PORT
        self.session_override = session_override
        self.log_level = log_level
        self.process: subprocess.Popen | None = None
        self._log_path: Path | None = None

    @property
    def is_remote(self) -> bool:
        """True для удалённого хоста (ферма): свой сервер не поднимаем никогда."""
        return self.address not in LOCAL_HOSTS

    @property
    def log_path(self) -> Path | None:
        return self._log_path

    def ensure_running(self) -> bool:
        """Удостовериться, что сервер отвечает. Возвращает True, если подняли сами.

        Для удалённого хоста (ферма) свой сервер не запускается: проба не
        прошла → честная ошибка про remote_url, а не про локальный `appium`
        в PATH (бинарник на runner'е и не должен стоять).
        """
        if is_appium_responsive(self.base_url, token=self.token):
            log.info("Appium уже доступен на %s — используем внешний сервер", self.base_url)
            return False

        if self.is_remote:
            hint = ""
            if self.token:
                hint = " Если ошибка повторяется — проверьте срок действия токена."
            raise AppiumServerError(
                f"Удалённый Appium-сервер {self.base_url} недоступен "
                f"(проба GET {self.base_url}/status не прошла)."
                f"{hint} Проверьте сеть/доступы фермы и base path в remote_url."
            )

        if not shutil.which("appium"):
            raise AppiumServerError(
                "Appium-сервер недоступен и бинарник `appium` не найден в PATH. "
                "Установите: npm install -g appium"
            )

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self._log_path = LOG_DIR / "appium_server.log"

        log.info("Appium недоступен на %s — запускаем собственный сервер", self.base_url)
        with self._log_path.open("ab") as log_file:
            log_file.write(
                f"--- автозапуск Appium фикстурой ({time.strftime('%Y-%m-%d %H:%M:%S')}) ---\n".encode()
            )
            argv = [
                "appium",
                "server",
                "--address",
                self.address,
                "--port",
                str(self.port),
                "--log",
                str(self._log_path),
                "--log-level",
                self.log_level,
            ]
            if self.session_override:
                argv.append("--session-override")
            self.process = subprocess.Popen(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        if not _wait_until_ready(self.base_url, STATUS_WAIT_TIMEOUT_S, token=self.token):
            self.stop()
            hint = ""
            if _is_port_in_use(self.address, self.port):
                hint = (
                    f"\nПодсказка: порт {self.port} занят другим процессом — "
                    f"проверьте `lsof -i :{self.port}`.\n"
                )
            log_tail = ""
            if self._log_path.exists():
                log_tail = "\n".join(self._log_path.read_text(encoding="utf-8").splitlines()[-30:])
            raise AppiumServerError(
                f"Appium-сервер не поднялся за {STATUS_WAIT_TIMEOUT_S} c на {self.base_url}.\n"
                f"{hint}"
                f"Хвост лога: {log_tail}"
            )

        log.info("Appium поднят (pid=%s), лог: %s", self.process.pid, self._log_path)
        return True

    def stop(self) -> None:
        """Остановить поднятый нами процесс сервера (внешний не трогается)."""
        if self.process is None:
            return
        if self.process.poll() is None:
            log.info("Останавливаем поднятый нами Appium (pid=%s)", self.process.pid)
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.process = None
