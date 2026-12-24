"""Local login/settings persistence and cookie import helpers."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from util.paths import project_root

from .models import Credentials

DATA_DIR_ENV = "CPP_TICKET_DATA_DIR"
_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+$")

LOGIN_SCHEMA = "cpp-ticket/login"
LOGIN_WARNING = (
    "此文件包含可登录你 AllCPP 账号的 Cookie，等同于账号密码："
    "请勿分享、上传或提交到任何在线服务，用完建议删除。"
)


def data_dir() -> Path:
    raw = os.environ.get(DATA_DIR_ENV)
    if raw:
        return Path(raw).expanduser().resolve()
    candidates = [
        Path.home() / ".cpp-ticket",
        project_root() / "cpp_data",
        Path(sys.executable).resolve().parent / "cpp_data",
        Path(tempfile.gettempdir()) / "cpp-ticket",
    ]
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
            resolved.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if os.access(resolved, os.W_OK):
            return resolved
    return (Path.home() / ".cpp-ticket").resolve()


def _atomic_write_json(path: Path, payload: dict[str, Any], *, private: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if private:
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class CredentialStore:
    """Store login state and last-used UI settings in the user's data dir."""

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        credentials_filename: str = "credentials.json",
    ) -> None:
        self.root = Path(root).expanduser().resolve() if root else data_dir()
        self.credentials_path = self.root / credentials_filename
        self.settings_path = self.root / "settings.json"
        self.pay_dir = self.root / "pay"

    def ensure_dir(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def load(self) -> Credentials:
        return Credentials.from_dict(_load_json(self.credentials_path))

    def save(self, credentials: Credentials) -> None:
        self.ensure_dir()
        _atomic_write_json(
            self.credentials_path,
            credentials.to_dict(),
            private=True,
        )

    def clear(self) -> Credentials:
        empty = Credentials(updated_at=0.0)
        self.save(empty)
        return empty

    def load_settings(self) -> dict[str, Any]:
        return _load_json(self.settings_path)

    def save_settings(self, settings: dict[str, Any]) -> None:
        self.ensure_dir()
        _atomic_write_json(self.settings_path, settings, private=False)


def _cookie_items_from_json(data: Any) -> dict[str, str]:
    if isinstance(data, dict):
        if isinstance(data.get("cookies"), list | dict):
            return _cookie_items_from_json(data["cookies"])
        if "name" in data and "value" in data:
            name = str(data.get("name") or "")
            if _COOKIE_NAME_RE.match(name):
                return {name: str(data.get("value") or "")}
            return {}
        if all(isinstance(value, (str, int, float)) for value in data.values()):
            return {
                str(name): str(value)
                for name, value in data.items()
                if _COOKIE_NAME_RE.match(str(name))
            }
        return {}
    if isinstance(data, list):
        cookies: dict[str, str] = {}
        for item in data:
            if isinstance(item, dict):
                cookies.update(_cookie_items_from_json(item))
            elif isinstance(item, str) and "=" in item:
                cookies.update(parse_cookie_string(item))
        return cookies
    return {}


def parse_cookie_string(cookie_text: str) -> dict[str, str]:
    """Parse browser cookie text, Cookie-Editor JSON, or a Netscape file.

    Values are kept verbatim: AllCPP cookies can contain percent-encoded
    characters, and decoding them would break the signed session.
    """

    cookies: dict[str, str] = {}
    raw = str(cookie_text or "").strip()
    if not raw:
        return cookies
    if raw[:1] in {"{", "["}:
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if parsed is not None:
            return _cookie_items_from_json(parsed)

    if raw.lower().startswith("cookie:"):
        raw = raw.split(":", 1)[1]
    for line in raw.replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("#") or line.startswith("Cookie:"):
            continue
        # Netscape cookie.txt: domain, flag, path, secure, expiry, name, value
        if "\t" in line:
            fields = line.split("\t")
            if len(fields) >= 7:
                name, value = fields[5].strip(), fields[6].strip()
                if _COOKIE_NAME_RE.match(name):
                    cookies[name] = value
            continue
        # Header format: name=value; name=value
        for chunk in line.split(";"):
            if "=" not in chunk:
                continue
            name, value = chunk.split("=", 1)
            name = name.strip()
            if not _COOKIE_NAME_RE.match(name):
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            cookies[name] = value
    return cookies


def extract_login_state(cookie_text: str = "") -> dict[str, str]:
    """Return normalized cookies from imported browser login text."""

    cookies = parse_cookie_string(cookie_text)
    if cookies.get("token"):
        cookies["token"] = cookies["token"].strip()
    return cookies


def build_login_export(credentials: Credentials) -> dict[str, Any]:
    """Build an exportable login-state payload (cookies + profile)."""

    if not credentials.is_logged_in:
        raise ValueError("当前未登录，无法导出登录态")
    cookies = credentials.auth_cookies()
    return {
        "schema": LOGIN_SCHEMA,
        "version": 1,
        "warning": LOGIN_WARNING,
        "login": {
            "token": credentials.token or cookies.get("token", ""),
            "account": credentials.account,
            "nickname": credentials.nickname,
            "user_id": credentials.user_id,
            "cookies": cookies,
        },
    }


def dump_login_export(path: str | Path, payload: dict[str, Any]) -> Path:
    target = Path(path)
    _atomic_write_json(target, payload, private=True)
    return target


def load_login_export(path: str | Path) -> dict[str, Any]:
    target = Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"无法读取登录态文件：{exc}") from exc
    except ValueError as exc:
        raise ValueError("登录态文件不是合法的 JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("登录态文件不是 JSON 对象")
    if data.get("schema") != LOGIN_SCHEMA:
        raise ValueError("不是 CPP抢票助手的登录态文件（schema 不匹配）")
    login = data.get("login")
    if not isinstance(login, dict):
        raise ValueError("登录态文件缺少 login 字段")
    raw_cookies = login.get("cookies")
    if isinstance(raw_cookies, dict):
        cookies = {str(k): str(v) for k, v in raw_cookies.items() if k}
    elif isinstance(raw_cookies, list):
        cookies = _cookie_items_from_json(raw_cookies)
    else:
        cookies = {}
    token = str(login.get("token") or cookies.get("token") or "")
    if not token:
        raise ValueError("登录态文件缺少 token")
    cookies["token"] = token
    return {
        "token": token,
        "account": str(login.get("account") or ""),
        "nickname": str(login.get("nickname") or ""),
        "user_id": int(login.get("user_id") or 0),
        "cookies": cookies,
    }


__all__ = [
    "CredentialStore",
    "DATA_DIR_ENV",
    "LOGIN_SCHEMA",
    "LOGIN_WARNING",
    "build_login_export",
    "data_dir",
    "dump_login_export",
    "extract_login_state",
    "load_login_export",
    "parse_cookie_string",
]
