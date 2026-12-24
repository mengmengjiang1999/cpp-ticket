"""Gradio desktop UI for the CPP ticket helper."""

from __future__ import annotations

import base64
import html
import re
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any

from util.env_sanitize import sanitize_no_proxy_for_httpx

# Gradio imports httpx.  The sanitizer must run before the first Gradio import
# on macOS terminals whose NO_PROXY contains IPv6 entries.
sanitize_no_proxy_for_httpx()

import gradio as gr
import loguru

from app_version import get_app_version
from cpp_ticket.client import CppClient
from cpp_ticket.constants import (
    APP_NAME,
    DEFAULT_DURATION_MINUTES,
    DEFAULT_INTERVAL_MS,
    LOGIN_URL,
    MAX_DURATION_MINUTES,
    PAY_CHANNELS,
    USER_TICKETS_URL,
)
from cpp_ticket.exceptions import CppError
from cpp_ticket.models import (
    CN_TZ,
    Credentials,
    EventInfo,
    RunConfig,
    TicketType,
    format_time_ms,
    mask_phone,
)
from cpp_ticket.notify import NotifierConfig
from cpp_ticket.parsing import parse_event_id
from cpp_ticket.portable import build_config, dump_config, load_config
from cpp_ticket.runner import RunManager, RunResult, parse_start_time
from cpp_ticket.store import (
    CredentialStore,
    build_login_export,
    dump_login_export,
    extract_login_state,
    load_login_export,
)
from util.paths import resource_path

STORE = CredentialStore()
QUERY_STORE = CredentialStore(credentials_filename="query_credentials.json")
RUNNER = RunManager(STORE)


# ---------------------------------------------------------------------------
# small presentation helpers
# ---------------------------------------------------------------------------
def _e(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _data_uri(path: Path) -> str:
    if not path.is_file():
        return ""
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _plain_text(value: str, *, limit: int = 360) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", str(value or ""))
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _mask_account(account: str) -> str:
    text = str(account or "")
    if not text:
        return "未记录账号"
    if "@" in text:
        name, _, domain = text.partition("@")
        return (name[:2] + "***@" + domain) if len(name) > 2 else "***@" + domain
    if text.isdigit():
        return mask_phone(text)
    return text[:2] + "***" if len(text) > 2 else "***"


def _account_html() -> str:
    credentials = STORE.load()
    if not credentials.is_logged_in:
        return (
            '<div class="cpp-account-card cpp-account-card--empty">'
            "尚未登录。请使用账号密码、短信验证码登录，或导入浏览器 Cookie。"
            "</div>"
        )
    name = _e(credentials.nickname or "CPP 账号")
    account = _e(_mask_account(credentials.account))
    status = ""
    if credentials.account_status == 2:
        status = (
            '<div class="cpp-account-warning">'
            "⚠️ 该账号还未完成答题，购票前请先到 CPP 官网/App 完成答题。"
            "</div>"
        )
    verified = "已验证" if credentials.verified else "待验证"
    return (
        '<div class="cpp-account-card">'
        f"✅ 已登录：<strong>{name}</strong> · {account}"
        f'<span style="color:#4b5563"> · {verified}</span>'
        f"{status}"
        "</div>"
    )


def _query_account_html() -> str:
    credentials = QUERY_STORE.load()
    if not credentials.is_logged_in:
        return (
            '<div class="cpp-account-card cpp-account-card--empty">'
            "未配置独立的余票查询账号：将使用下单账号查询余票。"
            "配置一个只负责查询的账号，可以大幅减少下单账号的轮询请求。"
            "</div>"
        )
    main = STORE.load()
    name = _e(credentials.nickname or "查询账号")
    account = _e(_mask_account(credentials.account))
    warnings: list[str] = []
    if credentials.account_status == 2:
        warnings.append("该查询账号还未完成答题，可能无法正常查看活动票档。")
    if (
        main.is_logged_in
        and credentials.account
        and main.account
        and credentials.account == main.account
    ):
        warnings.append("查询账号与下单账号相同，无法减少下单账号的请求。")
    warning_html = ""
    if warnings:
        warning_html = '<div class="cpp-account-warning">⚠️ ' + _e("；".join(warnings)) + "</div>"
    return (
        '<div class="cpp-account-card">'
        f"🔎 余票查询账号：<strong>{name}</strong> · {account}"
        '<span style="color:#4b5563"> · 仅查询，不参与下单</span>'
        f"{warning_html}"
        "</div>"
    )


def _hero_html() -> str:
    icon_data = _data_uri(resource_path("assets", "icon.png"))
    version = get_app_version()
    return f"""
    <section class="cpp-hero">
      <div>
        <div class="cpp-hero__eyebrow">AllCPP · CPP Ticket Helper · v{_e(version)}</div>
        <h1>CPP 抢票助手</h1>
        <p class="cpp-hero__sub">
          面向无差别同人站（AllCPP）的本地抢票工具：账号登录、活动与票档加载、
          实名购票人选择、开售定时、余票监控、签名下单与支付二维码。账号与配置只保存在本机。
        </p>
        <div class="cpp-hero__pills">
          <span class="cpp-pill">macOS</span>
          <span class="cpp-pill">Windows</span>
          <span class="cpp-pill">本地运行</span>
          <span class="cpp-pill">非官方工具</span>
        </div>
      </div>
      <div class="cpp-hero__logo" aria-label="CPP抢票助手图标">
        {f'<img src="{icon_data}" alt="CPP抢票助手">' if icon_data else ""}
      </div>
    </section>
    """


def _event_html(event: EventInfo) -> str:
    description = _plain_text(event.description)
    image = (
        f'<img class="cpp-event__cover" src="{_e(event.logo_url)}" alt="">'
        if event.logo_url
        else ""
    )
    link = f'<a href="{_e(event.detail_url)}" target="_blank">打开 CPP 活动/票务页面</a>'
    return f"""
    <div class="cpp-event-card">
      {image}
      <div class="cpp-event-card__body">
        <div class="cpp-kicker">{_e(event.type_name or "同人活动")}</div>
        <h3>{_e(event.name)}</h3>
        <div class="cpp-event-meta">{_e(event.date_range)}</div>
        <div class="cpp-event-meta">{_e(event.place)}</div>
        {f'<p class="cpp-note">{_e(description)}</p>' if description else ""}
        <div class="cpp-event-links">{link}</div>
      </div>
    </div>
    """


def _ticket_state(ticket: TicketType) -> dict[str, Any]:
    return {
        "id": ticket.id,
        "name": ticket.name,
        "price": ticket.price,
        "remainder": ticket.remainder,
        "purchase_num": ticket.purchase_num,
        "lock_num": ticket.lock_num,
        "sell_start_ms": ticket.sell_start_ms,
        "realname_auth": ticket.realname_auth,
        "square": ticket.square,
        "label": ticket.label,
    }


def _ticket_limit(ticket: dict[str, Any]) -> int:
    limit = int(ticket.get("purchase_num") or 0)
    return max(1, min(4, limit)) if limit else 4


def _ticket_note(ticket: dict[str, Any] | None) -> str:
    if not ticket:
        return ""
    rows = [
        f"票档：<strong>{_e(ticket.get('name'))}</strong>"
        + (f"（{_e(ticket.get('square'))}）" if ticket.get("square") else ""),
        f"单价：<strong>¥{int(ticket.get('price') or 0) / 100:.2f}</strong>",
        f"当前余票：<strong>{int(ticket.get('remainder') or 0)}</strong>",
    ]
    if ticket.get("purchase_num"):
        rows.append(f"每人限购：{int(ticket['purchase_num'])} 张")
    if ticket.get("sell_start_ms"):
        rows.append(f"开售时间：{_e(format_time_ms(ticket['sell_start_ms']))}")
    if ticket.get("realname_auth"):
        rows.append("实名要求：<strong>需要实名购票人</strong>，请按购票数量勾选")
    else:
        rows.append("实名要求：不需要实名购票人")
    return "<div class='cpp-ticket-note'>" + "<br>".join(rows) + "</div>"


def _purchaser_choices(purchasers: list[Any]) -> list[tuple[str, str]]:
    return [(purchaser.label, str(purchaser.id)) for purchaser in purchasers]


def _preserve_selected(current: list[str] | None, choices: list[tuple[str, str]]) -> list[str]:
    allowed = {value for _, value in choices}
    return [str(value) for value in (current or []) if str(value) in allowed]


def _load_credentials() -> Credentials:
    return STORE.load()


def _client_from_store() -> CppClient:
    return CppClient(_load_credentials())


def _query_credentials() -> Credentials | None:
    credentials = QUERY_STORE.load()
    return credentials if credentials.is_logged_in else None


def _query_client_from_store() -> CppClient | None:
    credentials = _query_credentials()
    return CppClient(credentials) if credentials is not None else None


def _login_error_text(exc: Exception) -> str:
    if isinstance(exc, CppError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# callbacks: login
# ---------------------------------------------------------------------------
def _login_password(account: str, password: str) -> tuple[str, str, Any]:
    account = str(account or "").strip()
    if not account or not password:
        return _account_html(), "❌ 请输入账号和密码。", gr.update()
    client = CppClient()
    try:
        credentials = client.login(account, password)
    except Exception as exc:
        return _account_html(), f"❌ 登录失败：{_e(_login_error_text(exc))}", gr.update()
    STORE.save(credentials)
    name = credentials.nickname or credentials.account or account
    return (
        _account_html(),
        f"✅ 登录成功：**{_e(name)}**。如果该账号需要答题，请先到 CPP 官网/App 完成。",
        gr.update(value=""),
    )


def _send_sms(phone: str) -> str:
    phone = str(phone or "").strip()
    if not phone:
        return "❌ 请输入手机号。"
    client = CppClient()
    try:
        message = client.send_sms_code(phone)
    except Exception as exc:
        return f"❌ 验证码发送失败：{_e(_login_error_text(exc))}"
    return (
        f"✅ 已向 {_e(mask_phone(phone))} 发送验证码（{_e(message)}）。"
        "如未收到，请检查手机号或稍后重试。"
    )


def _login_sms(phone: str, code: str) -> tuple[str, str, Any]:
    phone = str(phone or "").strip()
    code = str(code or "").strip()
    if not phone or not code:
        return _account_html(), "❌ 请输入手机号和验证码。", gr.update()
    client = CppClient()
    try:
        credentials = client.login_with_code(phone, code)
    except Exception as exc:
        return _account_html(), f"❌ 登录失败：{_e(_login_error_text(exc))}", gr.update()
    STORE.save(credentials)
    name = credentials.nickname or credentials.account or phone
    return (
        _account_html(),
        f"✅ 登录成功：**{_e(name)}**。",
        gr.update(value=""),
    )


def _import_cookie(cookie_text: str) -> tuple[str, str, Any]:
    cookies = extract_login_state(cookie_text)
    if not cookies:
        return (
            _account_html(),
            "❌ 没识别到 Cookie。请粘贴 `token=...; JSESSIONID=...` 或浏览器导出的 Cookie JSON。",
            gr.update(),
        )
    if not cookies.get("token"):
        return (
            _account_html(),
            "❌ Cookie 中缺少 `token`，请从 cp.allcpp.cn 重新复制。",
            gr.update(),
        )
    client = CppClient()
    try:
        credentials = client.verify_cookies(cookies)
    except Exception as exc:
        return (
            _account_html(),
            f"❌ 登录态校验失败：{_e(_login_error_text(exc))}。请确认 Cookie 来自当前登录的浏览器且未过期。",
            gr.update(),
        )
    STORE.save(credentials)
    return (
        _account_html(),
        "✅ Cookie 校验通过并已保存。建议尽快完成抢票；登录态过期后请重新导入。",
        gr.update(value=""),
    )


def _logout() -> tuple[str, str, Any, str]:
    STORE.clear()
    return (
        _account_html(),
        "已退出本地登录态。服务器端会话可能需要等待自然过期。",
        gr.update(choices=[], value=[]),
        "登录后可读取购票人。",
    )


def _export_login_state() -> tuple[Any, str]:
    credentials = STORE.load()
    if not credentials.is_logged_in:
        return gr.update(value=None, visible=False), "❌ 当前未登录，无法导出登录态。"
    payload = build_login_export(credentials)
    export_dir = STORE.root / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(CN_TZ).strftime("%Y%m%d-%H%M%S")
    path = dump_login_export(export_dir / f"cpp-login-{stamp}.json", payload)
    name = credentials.nickname or credentials.account or "CPP 账号"
    return (
        gr.update(value=str(path), visible=True),
        f"✅ 已导出 **{_e(name)}** 的登录态。\n\n"
        "⚠️ 该文件包含 Cookie/token，等同于账号密码；请勿分享或上传，"
        f"只在自己的可信设备间迁移，用完建议删除。\n\n文件：`{path}`",
    )


def _import_login_file(file_path: Any) -> tuple[str, str]:
    if not file_path:
        return _account_html(), gr.update()
    try:
        login = load_login_export(str(file_path))
    except ValueError as exc:
        return _account_html(), f"❌ {_e(exc)}"
    client = CppClient()
    try:
        credentials = client.verify_cookies(login["cookies"])
    except Exception as exc:
        return (
            _account_html(),
            f"❌ 登录态文件校验失败：{_e(_login_error_text(exc))}（文件可能已过期）。",
        )
    if login.get("account") and not credentials.account:
        credentials.account = str(login["account"])
    if login.get("nickname") and not credentials.nickname:
        credentials.nickname = str(login["nickname"])
    STORE.save(credentials)
    return _account_html(), "✅ 登录态文件校验通过并已恢复。建议用完后删除该文件。"


# ---------------------------------------------------------------------------
# callbacks: query-only account
# ---------------------------------------------------------------------------
def _query_login_password(account: str, password: str) -> tuple[str, str, Any]:
    account = str(account or "").strip()
    if not account or not password:
        return _query_account_html(), "❌ 请输入查询账号和密码。", gr.update()
    client = CppClient()
    try:
        credentials = client.login(account, password)
    except Exception as exc:
        return (
            _query_account_html(),
            f"❌ 查询账号登录失败：{_e(_login_error_text(exc))}",
            gr.update(),
        )
    QUERY_STORE.save(credentials)
    name = credentials.nickname or credentials.account or account
    warning = " 该账号还未完成答题，可能看不到票档。" if credentials.account_status == 2 else ""
    return (
        _query_account_html(),
        f"✅ 查询账号登录成功：**{_e(name)}**。{warning}",
        gr.update(value=""),
    )


def _query_import_cookie(cookie_text: str) -> tuple[str, str, Any]:
    cookies = extract_login_state(cookie_text)
    if not cookies:
        return (
            _query_account_html(),
            "❌ 没识别到查询账号 Cookie。请粘贴 `token=...; JSESSIONID=...` 或浏览器导出的 Cookie JSON。",
            gr.update(),
        )
    if not cookies.get("token"):
        return (
            _query_account_html(),
            "❌ 查询账号 Cookie 中缺少 `token`，请从对应账号的浏览器重新复制。",
            gr.update(),
        )
    client = CppClient()
    try:
        credentials = client.verify_cookies(cookies)
    except Exception as exc:
        return (
            _query_account_html(),
            "❌ 查询账号 Cookie 校验失败："
            f"{_e(_login_error_text(exc))}。请确认 Cookie 来自查询账号的当前登录会话。",
            gr.update(),
        )
    QUERY_STORE.save(credentials)
    return (
        _query_account_html(),
        "✅ 查询账号 Cookie 校验通过并已保存；它只会用于票档查询。",
        gr.update(value=""),
    )


def _query_logout() -> tuple[str, str]:
    QUERY_STORE.clear()
    return _query_account_html(), "已清除查询账号；下次运行将回退为使用下单账号查询。"


# ---------------------------------------------------------------------------
# callbacks: event, ticket and purchasers
# ---------------------------------------------------------------------------
def _refresh_purchasers(
    event_value: str,
    ticket_value: str,
    selected: list[str] | None,
) -> tuple[Any, str]:
    credentials = _load_credentials()
    if not credentials.is_logged_in:
        return (
            gr.update(choices=[], value=[]),
            "登录后可读取常用购票人。请先完成登录。",
        )
    try:
        purchasers = _client_from_store().get_purchasers()
    except Exception as exc:
        return (
            gr.update(choices=[], value=[]),
            f"❌ 读取购票人失败：{_e(exc)}",
        )
    choices = _purchaser_choices(purchasers)
    selected_values = _preserve_selected(selected, choices)
    if not choices:
        info = "账号下暂无常用购票人。请先在 CPP 官网/App 的「购票人管理」中添加实名信息。"
    else:
        info = f"已读取 {len(choices)} 位购票人。实名票档请按购票数量勾选，开售后不可修改。"
    return gr.update(choices=choices, value=selected_values), info


def _load_event(
    event_input: str,
    current_ticket: str | None,
    current_quantity: float | int | None,
    current_purchasers: list[str] | None,
) -> tuple[Any, Any, Any, Any, Any, Any, Any, str, str]:
    try:
        event_id = parse_event_id(event_input)
    except ValueError as exc:
        return (
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            "",
            f"❌ {_e(exc)}",
        )

    client = _client_from_store()
    try:
        event = client.get_event(event_id)
        ticket_data = client.get_ticket_data(event_id)
    except CppError as exc:
        return (
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            gr.update(),
            "",
            f"❌ 加载失败：{_e(exc)}",
        )

    if not event.name and ticket_data.event.name:
        event.name = ticket_data.event.name
    tickets = ticket_data.tickets
    if not tickets:
        return (
            _event_html(event),
            gr.update(choices=[], value=None),
            gr.update(),
            gr.update(),
            gr.update(choices=[], value=[]),
            "",
            gr.update(),
            "",
            "❌ 该活动当前没有可售票档（或尚未公布票档）。",
        )

    choices = [(ticket.label, str(ticket.id)) for ticket in tickets]
    allowed = {str(ticket.id) for ticket in tickets}
    ticket_id = str(current_ticket or "")
    if ticket_id not in allowed:
        ticket_id = str(tickets[0].id)
    selected_ticket = next(ticket for ticket in tickets if str(ticket.id) == ticket_id)
    limit = _ticket_limit(_ticket_state(selected_ticket))
    try:
        quantity = int(current_quantity or 1)
    except (TypeError, ValueError):
        quantity = 1
    quantity = max(1, min(limit, quantity))
    start_time = (
        format_time_ms(selected_ticket.sell_start_ms) if selected_ticket.sell_start_ms else ""
    )
    state = {str(ticket.id): _ticket_state(ticket) for ticket in tickets}
    state["__event__"] = {
        "id": event.id,
        "name": event.name,
        "date": event.date_range,
        "place": event.place,
    }

    purchaser_update, purchaser_info = _refresh_purchasers(
        str(event_id), ticket_id, current_purchasers
    )
    if not _load_credentials().is_logged_in:
        purchaser_info = "登录后可读取常用购票人；当前仍可查看活动与票档。"
    feedback = f"✅ 已加载 **{_e(event.name)}**，共 {len(tickets)} 个票档。" + (
        " 登录后可选择实名购票人。" if not _load_credentials().is_logged_in else ""
    )
    return (
        _event_html(event),
        gr.update(choices=choices, value=ticket_id),
        gr.update(value=quantity, maximum=limit),
        start_time,
        purchaser_update,
        _ticket_note(_ticket_state(selected_ticket)),
        state,
        purchaser_info,
        feedback,
    )


def _on_ticket_change(
    ticket_value: str | None,
    current_quantity: float | int | None,
    tickets_state: dict[str, Any] | None,
) -> tuple[Any, Any, Any]:
    tickets_state = tickets_state or {}
    ticket = tickets_state.get(str(ticket_value or ""))
    if not ticket:
        return gr.update(), gr.update(), gr.update()
    limit = _ticket_limit(ticket)
    try:
        quantity = int(current_quantity or 1)
    except (TypeError, ValueError):
        quantity = 1
    quantity = max(1, min(limit, quantity))
    start_time = format_time_ms(ticket.get("sell_start_ms")) if ticket.get("sell_start_ms") else ""
    return (
        _ticket_note(ticket),
        gr.update(value=quantity, maximum=limit),
        start_time,
    )


def _export_config(
    event_input: str,
    ticket_value: str | None,
    quantity: float | int | None,
    selected_purchasers: list[str] | None,
    start_time: str,
    interval_ms: float | int | None,
    duration_minutes: float | int | None,
    payment_channel: str,
    submit_at_start: bool,
    fast_phase_minutes: float | int | None,
    camping_interval_ms: float | int | None,
    auto_switch_to_camping: bool,
    max_tickets: float | int | None,
    auto_open_payment: bool,
    tickets_state: dict[str, Any] | None,
) -> tuple[Any, str]:
    try:
        event_id = parse_event_id(event_input)
    except ValueError as exc:
        return gr.update(value=None, visible=False), f"❌ {_e(exc)}"

    tickets_state = tickets_state or {}
    ticket = tickets_state.get(str(ticket_value or ""))
    if not ticket:
        return (
            gr.update(value=None, visible=False),
            "❌ 请先加载活动并选择票档，再导出配置。",
        )

    event_meta = tickets_state.get("__event__")
    if not isinstance(event_meta, dict):
        event_meta = {}
    event_meta = {**event_meta, "id": event_meta.get("id") or event_id}
    try:
        payload = build_config(
            event=event_meta,
            ticket=ticket,
            quantity=int(quantity or 1),
            purchaser_ids=list(selected_purchasers or []),
            run={
                "start_time": start_time,
                "interval_ms": interval_ms,
                "duration_minutes": duration_minutes,
                "payment_channel": payment_channel,
                "submit_at_start": submit_at_start,
                "fast_phase_minutes": fast_phase_minutes,
                "camping_interval_ms": camping_interval_ms,
                "auto_switch_to_camping": auto_switch_to_camping,
                "max_tickets": max_tickets,
                "auto_open_payment": auto_open_payment,
            },
        )
    except ValueError as exc:
        return gr.update(value=None, visible=False), f"❌ {_e(exc)}"

    export_dir = STORE.root / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(CN_TZ).strftime("%Y%m%d-%H%M%S")
    ticket_id = int(ticket.get("id") or 0)
    path = dump_config(
        export_dir / f"cpp-config-{event_id}-{ticket_id}-{stamp}.json",
        payload,
    )
    name = str(event_meta.get("name") or event_id)
    return (
        gr.update(value=str(path), visible=True),
        f"✅ 已导出 **{_e(name)}** 的抢票配置。\n\n"
        "配置包含活动、票档、数量、购票人 ID 和开售/重试设置；"
        "**不包含 Cookie/token**，但包含购票人 ID，请仅保存在自己的可信设备上。\n\n"
        f"文件：`{path}`",
    )


def _import_config(file_path: Any) -> tuple[Any, ...]:
    """Load a JSON config and fill the event, ticket, purchaser and run fields.

    Importing never starts a run.  The user must review the summary and click
    「开始抢票」 explicitly.
    """

    unchanged = gr.update()
    if not file_path:
        return (
            *(unchanged for _ in range(19)),
            "请选择从「活动与票档」导出的 JSON 配置文件。",
            "",
        )

    try:
        config = load_config(str(file_path))
    except ValueError as exc:
        return (
            *(unchanged for _ in range(19)),
            f"❌ 导入失败：{_e(exc)}",
            "",
        )

    event = config.get("event") or {}
    selection = config.get("selection") or {}
    run = config.get("run") or {}
    event_id = int(event.get("id") or 0)
    ticket_id = int(selection.get("ticket_type_id") or 0)
    event_ref = str(event.get("url") or event_id)
    quantity = int(selection.get("quantity") or 1)
    purchaser_ids = [str(value) for value in (selection.get("purchaser_ids") or [])]

    loaded = _load_event(event_ref, str(ticket_id), quantity, purchaser_ids)
    (
        event_info_update,
        ticket_update,
        quantity_update,
        loaded_start_time,
        purchaser_update,
        ticket_note_update,
        state_update,
        purchaser_info_update,
        event_feedback_update,
    ) = loaded

    if str(event_feedback_update or "").startswith("❌"):
        return (
            event_ref,
            event_info_update,
            ticket_update,
            quantity_update,
            loaded_start_time,
            purchaser_update,
            ticket_note_update,
            state_update,
            purchaser_info_update,
            event_feedback_update,
            *(unchanged for _ in range(9)),
            f"❌ 导入失败：{_e(event_feedback_update)}",
            "",
        )

    warnings: list[str] = []
    if str(ticket_update.get("value")) != str(ticket_id):
        warnings.append("配置中的票档在当前活动中不存在，已保留活动但未应用该票档")
    if int(quantity_update.get("value") or 0) != quantity:
        warnings.append(
            f"配置数量 {quantity} 超过当前票档限购，已调整为 {quantity_update.get('value')}"
        )
    selected_purchasers = [str(value) for value in (purchaser_update.get("value") or [])]
    missing_purchasers = [value for value in purchaser_ids if value not in selected_purchasers]
    if missing_purchasers:
        warnings.append(f"有 {len(missing_purchasers)} 位配置中的购票人不在当前账号中，已忽略")

    start_time = str(run.get("start_time") or "").strip() or loaded_start_time
    interval = int(run.get("interval_ms") or DEFAULT_INTERVAL_MS)
    duration = int(run.get("duration_minutes") or DEFAULT_DURATION_MINUTES)
    channel = str(run.get("payment_channel") or "wechat")
    if channel not in PAY_CHANNELS:
        channel = "wechat"
    submit_at_start = bool(run.get("submit_at_start", True))
    fast_phase = float(
        run.get("fast_phase_minutes") if run.get("fast_phase_minutes") is not None else 3.0
    )
    camping_interval = int(run.get("camping_interval_ms") or 1000)
    auto_switch = bool(run.get("auto_switch_to_camping", True))
    max_tickets = int(run.get("max_tickets") or 0)
    auto_open_payment = bool(run.get("auto_open_payment", False))

    event_name = str(event.get("name") or event_id)
    ticket_name = str(selection.get("ticket_name") or ticket_id)
    summary = (
        "### 已导入配置\n"
        f"- 活动：**{_e(event_name)}**（ID {event_id}）\n"
        f"- 票档：**{_e(ticket_name)}**（ID {ticket_id}）\n"
        f"- 数量：{quantity}\n"
        f"- 开售时间：{_e(start_time or '立即')}\n"
        f"- 快刷间隔：{interval}ms；快刷时长：{fast_phase:g} 分钟\n"
        f"- 蹲余票间隔：{camping_interval}ms；自动转入蹲余票：{'是' if auto_switch else '否'}\n"
        f"- 最长运行：{duration} 分钟；总票数上限：{max_tickets or '不限'}\n"
        f"- 成功后自动打开支付页：{'是' if auto_open_payment else '否'}\n"
        f"- 支付方式：{_e(PAY_CHANNELS.get(channel, channel))}\n"
        f"- 开售瞬间直接下单：{'是' if submit_at_start else '否（先查余票）'}\n"
        f"- 购票人：{len(selected_purchasers)} 位\n\n"
        "请核对后点击「开始抢票」。**导入不会自动开始抢票。**"
    )
    if warnings:
        summary += "\n\n⚠️ " + "；".join(warnings)
    feedback = "✅ 配置已导入，请核对下方信息后再开始抢票。"
    if warnings:
        feedback += " 有警告：" + "；".join(warnings)

    return (
        event_ref,
        event_info_update,
        ticket_update,
        quantity_update,
        start_time,
        purchaser_update,
        ticket_note_update,
        state_update,
        purchaser_info_update,
        event_feedback_update,
        gr.update(value=interval),
        gr.update(value=duration),
        gr.update(value=channel),
        gr.update(value=submit_at_start),
        gr.update(value=fast_phase),
        gr.update(value=camping_interval),
        gr.update(value=auto_switch),
        gr.update(value=max_tickets),
        gr.update(value=auto_open_payment),
        feedback,
        summary,
    )


# ---------------------------------------------------------------------------
# callbacks: run
# ---------------------------------------------------------------------------
def _update_settings(**changes: Any) -> None:
    settings = STORE.load_settings()
    settings.update(changes)
    STORE.save_settings(settings)


def _notifier_from_fields(
    serverchan: str,
    bark: str,
    pushplus: str,
    telegram_token: str,
    telegram_chat: str,
    webhook: str,
) -> NotifierConfig:
    return NotifierConfig(
        serverchan_key=str(serverchan or "").strip(),
        bark_url=str(bark or "").strip(),
        pushplus_token=str(pushplus or "").strip(),
        telegram_bot_token=str(telegram_token or "").strip(),
        telegram_chat_id=str(telegram_chat or "").strip(),
        webhook_url=str(webhook or "").strip(),
    )


def _notify_settings(notifier: NotifierConfig) -> dict[str, str]:
    return {
        "serverchan": notifier.serverchan_key,
        "bark": notifier.bark_url,
        "pushplus": notifier.pushplus_token,
        "telegram_token": notifier.telegram_bot_token,
        "telegram_chat": notifier.telegram_chat_id,
        "webhook": notifier.webhook_url,
    }


def _queue_summary(queue: list[dict[str, Any]] | None) -> str:
    items = list(queue or [])
    if not items:
        return (
            "队列为空。先选好一个活动/票档，再点「将当前配置加入队列」。"
            "同一活动同一场次（DAY1/DAY2）的任务会自动冲突：任意一个成功后，其余自动停止。"
        )
    lines = [f"### 队列中 {len(items)} 个任务", ""]
    for index, item in enumerate(items, start=1):
        event_name = str(item.get("event_name") or item.get("event_id") or "")
        ticket_name = str(item.get("ticket_name") or item.get("ticket_type_id") or "")
        square = str(item.get("square") or "-")
        lines.append(
            f"{index}. **{_e(event_name)}** · {_e(ticket_name)} · "
            f"{item.get('count', 1)} 张 · {_e(square)} · "
            f"开售 {_e(item.get('start_time') or '立即')}"
        )
    lines.append("")
    lines.append("同一活动同一场次的任务会互相排斥；不同场次（如 DAY1/DAY2）可以同时保留。")
    return "\n".join(lines)


def _build_run_config(
    event_input: str,
    ticket_value: str | None,
    quantity: float | int | None,
    selected_purchasers: list[str] | None,
    start_time: str,
    interval_ms: float | int | None,
    duration_minutes: float | int | None,
    payment_channel: str,
    submit_at_start: bool,
    fast_phase_minutes: float | int | None,
    camping_interval_ms: float | int | None,
    auto_switch_to_camping: bool,
    max_tickets: float | int | None,
    auto_open_payment: bool,
    tickets_state: dict[str, Any] | None,
) -> tuple[RunConfig | None, str]:
    try:
        event_id = parse_event_id(event_input)
    except ValueError as exc:
        return None, f"❌ {_e(exc)}"
    try:
        ticket_id = int(ticket_value or 0)
    except (TypeError, ValueError):
        ticket_id = 0
    if not ticket_id:
        return None, "❌ 请先加载活动并选择票档。"

    tickets_state = tickets_state or {}
    ticket = tickets_state.get(str(ticket_id))
    if not ticket:
        return None, "❌ 票档信息已失效，请重新加载活动。"
    if ticket.get("realname_auth") and len(selected_purchasers or []) != int(quantity or 1):
        return None, f"❌ 该票档需要实名购票人，请选择恰好 {int(quantity or 1)} 位购票人。"
    if ticket.get("realname_auth") and not selected_purchasers:
        return None, "❌ 该票档需要实名购票人，请先勾选购票人。"
    if int(quantity or 1) > _ticket_limit(ticket):
        return None, f"❌ 该票档每人最多购买 {_ticket_limit(ticket)} 张。"
    if str(start_time or "").strip():
        try:
            parse_start_time(str(start_time))
        except ValueError as exc:
            return None, f"❌ {exc}"
    event_meta = tickets_state.get("__event__")
    if not isinstance(event_meta, dict):
        event_meta = {}
    try:
        interval = max(250, min(5000, int(interval_ms or DEFAULT_INTERVAL_MS)))
        duration = max(
            1, min(MAX_DURATION_MINUTES, int(duration_minutes or DEFAULT_DURATION_MINUTES))
        )
        count = max(1, min(_ticket_limit(ticket), int(quantity or 1)))
        config = RunConfig(
            event_id=event_id,
            ticket_type_id=ticket_id,
            ticket_name=str(ticket.get("name") or ""),
            event_name=str(event_meta.get("name") or ""),
            count=count,
            purchaser_ids=[
                int(value) for value in (selected_purchasers or []) if str(value).isdigit()
            ],
            start_time=str(start_time or "").strip(),
            interval_ms=interval,
            duration_minutes=duration,
            payment_channel=str(payment_channel or "wechat"),
            submit_at_start=bool(submit_at_start),
            square=str(ticket.get("square") or ""),
            fast_phase_minutes=max(0.0, min(60.0, float(fast_phase_minutes or 0))),
            camping_interval_ms=max(500, min(10000, int(camping_interval_ms or 1000))),
            auto_switch_to_camping=bool(auto_switch_to_camping),
            max_tickets=max(0, min(100, int(max_tickets or 0))),
            auto_open_payment=bool(auto_open_payment),
        ).normalized()
    except Exception as exc:
        return None, f"❌ 配置无效：{_e(exc)}"
    return config, ""


def _on_start(
    event_input: str,
    ticket_value: str | None,
    quantity: float | int | None,
    selected_purchasers: list[str] | None,
    start_time: str,
    interval_ms: float | int | None,
    duration_minutes: float | int | None,
    payment_channel: str,
    submit_at_start: bool,
    fast_phase_minutes: float | int | None,
    camping_interval_ms: float | int | None,
    auto_switch_to_camping: bool,
    max_tickets: float | int | None,
    auto_open_payment: bool,
    notify_serverchan: str,
    notify_bark: str,
    notify_pushplus: str,
    notify_telegram_token: str,
    notify_telegram_chat: str,
    notify_webhook: str,
    tickets_state: dict[str, Any] | None,
) -> str:
    if RUNNER.is_running:
        return "⚠️ 当前已有抢票任务在运行；请先停止或等待结束。"
    credentials = _load_credentials()
    if not credentials.is_logged_in:
        return "❌ 请先在「账号登录」中登录 AllCPP 账号。"
    config, error = _build_run_config(
        event_input,
        ticket_value,
        quantity,
        selected_purchasers,
        start_time,
        interval_ms,
        duration_minutes,
        payment_channel,
        submit_at_start,
        fast_phase_minutes,
        camping_interval_ms,
        auto_switch_to_camping,
        max_tickets,
        auto_open_payment,
        tickets_state,
    )
    if config is None:
        return error
    notifier = _notifier_from_fields(
        notify_serverchan,
        notify_bark,
        notify_pushplus,
        notify_telegram_token,
        notify_telegram_chat,
        notify_webhook,
    )
    try:
        client = _client_from_store()
        query_client = _query_client_from_store()
        RUNNER.start(config, client, query_client=query_client, notifier=notifier)
    except Exception as exc:
        return f"❌ 启动失败：{_e(_login_error_text(exc))}"

    _update_settings(
        event=str(event_input or "").strip(),
        ticket_id=config.ticket_type_id,
        quantity=config.count,
        start_time=config.start_time,
        interval_ms=config.interval_ms,
        duration_minutes=config.duration_minutes,
        payment_channel=config.payment_channel,
        submit_at_start=config.submit_at_start,
        fast_phase_minutes=config.fast_phase_minutes,
        camping_interval_ms=config.camping_interval_ms,
        auto_switch_to_camping=config.auto_switch_to_camping,
        max_tickets=config.max_tickets,
        auto_open_payment=config.auto_open_payment,
        notify=_notify_settings(notifier),
    )
    target = f"；预计开售时间 {config.start_time}" if config.start_time else "；立即开始"
    return f"✅ 已启动抢票{_e(target)}。运行日志见下方；成功后请及时支付。"


def _on_stop() -> str:
    RUNNER.stop()
    return "已发送停止请求。如果下单请求已经发出，程序会等待该请求返回。"


def _add_to_queue(
    event_input: str,
    ticket_value: str | None,
    quantity: float | int | None,
    selected_purchasers: list[str] | None,
    start_time: str,
    interval_ms: float | int | None,
    duration_minutes: float | int | None,
    payment_channel: str,
    submit_at_start: bool,
    fast_phase_minutes: float | int | None,
    camping_interval_ms: float | int | None,
    auto_switch_to_camping: bool,
    max_tickets: float | int | None,
    auto_open_payment: bool,
    tickets_state: dict[str, Any] | None,
    queue: list[dict[str, Any]] | None,
) -> tuple[Any, str, str]:
    config, error = _build_run_config(
        event_input,
        ticket_value,
        quantity,
        selected_purchasers,
        start_time,
        interval_ms,
        duration_minutes,
        payment_channel,
        submit_at_start,
        fast_phase_minutes,
        camping_interval_ms,
        auto_switch_to_camping,
        max_tickets,
        auto_open_payment,
        tickets_state,
    )
    if config is None:
        return gr.update(), _queue_summary(queue), error
    items = list(queue or [])
    data = config.to_dict()
    key = (
        data["event_id"],
        data["ticket_type_id"],
        data["count"],
        tuple(data["purchaser_ids"]),
        data["square"],
        data["start_time"],
    )
    for existing in items:
        existing_key = (
            existing.get("event_id"),
            existing.get("ticket_type_id"),
            existing.get("count"),
            tuple(existing.get("purchaser_ids") or []),
            existing.get("square"),
            existing.get("start_time"),
        )
        if existing_key == key:
            return gr.update(), _queue_summary(items), "⚠️ 这个配置已经在队列里了。"
    items.append(data)
    _update_settings(queue=items)
    return (
        items,
        _queue_summary(items),
        f"✅ 已加入队列：{_e(config.event_name or config.event_id)} · "
        f"{_e(config.ticket_name)} · {config.count} 张。",
    )


def _clear_queue(queue: list[dict[str, Any]] | None) -> tuple[Any, str, str]:
    _update_settings(queue=[])
    return [], _queue_summary([]), "已清空任务队列。"


def _start_queue(
    queue: list[dict[str, Any]] | None,
    max_tickets: float | int | None,
    notify_serverchan: str,
    notify_bark: str,
    notify_pushplus: str,
    notify_telegram_token: str,
    notify_telegram_chat: str,
    notify_webhook: str,
) -> str:
    if RUNNER.is_running:
        return "⚠️ 当前已有抢票任务在运行；请先停止或等待结束。"
    credentials = _load_credentials()
    if not credentials.is_logged_in:
        return "❌ 请先在「账号登录」中登录 AllCPP 账号。"
    items = list(queue or [])
    if not items:
        return "❌ 任务队列为空，请先把当前配置加入队列。"
    try:
        configs = [RunConfig.from_dict(item).normalized() for item in items]
        cap = max(0, min(100, int(max_tickets or 0)))
        for config in configs:
            config.max_tickets = cap
        notifier = _notifier_from_fields(
            notify_serverchan,
            notify_bark,
            notify_pushplus,
            notify_telegram_token,
            notify_telegram_chat,
            notify_webhook,
        )
        query_credentials = _query_credentials()
        RUNNER.start_many(
            configs,
            credentials,
            query_credentials=query_credentials,
            notifier=notifier,
        )
    except Exception as exc:
        return f"❌ 启动队列失败：{_e(_login_error_text(exc))}"
    _update_settings(max_tickets=cap, notify=_notify_settings(notifier))
    return (
        f"✅ 已启动 {len(configs)} 个任务。"
        "同活动同场次的任务会互相排斥，任意一个成功后其余自动停止。"
    )


def _status_html(state: str, result: RunResult | None) -> str:
    if state == "running":
        return (
            '<div class="cpp-run-status cpp-run-status--running">'
            "⏳ 正在运行：请保持程序打开，不要关闭本页面。"
            "</div>"
        )
    if state in {"success", "failed", "blocked", "uncertain", "stopped"}:
        label = {
            "success": "✅ 下单成功",
            "failed": "❌ 未抢到 / 运行失败",
            "blocked": "⛔ 需要人工处理",
            "uncertain": "⚠️ 订单结果不确定",
            "stopped": "⏹ 已停止",
        }.get(state, state)
        return (
            '<div class="cpp-run-status">'
            f"{label}" + (f"：{_e(result.message)}" if result and result.message else "") + "</div>"
        )
    return '<div class="cpp-run-status">尚未开始。登录、加载活动、选择票档后即可开始。</div>'


def _result_html(result: RunResult | None) -> str:
    if not result or not result.success:
        if result and result.state == "uncertain":
            return (
                '<div class="cpp-result cpp-result--failed">'
                "⚠️ <strong>下单结果不确定</strong>。请不要重复提交，先打开 CPP「我的票单 → 待付款」"
                "核实是否已经生成订单；如果已经生成，必须立即支付。"
                "</div>"
            )
        if result and result.state == "blocked":
            return (
                '<div class="cpp-result cpp-result--failed">'
                "⛔ 平台要求完成人机校验或答题。本工具不会自动破解验证码；"
                "不会代答，请到 CPP 官网/App 手动完成，再重新登录或导入最新 Cookie。"
                "</div>"
            )
        return ""
    order = result.order
    lines = ["<div class='cpp-result cpp-result--success'>", "<strong>下单成功</strong>"]
    if order and order.order_id:
        lines.append(f"<div>订单号：<code>{_e(order.order_id)}</code></div>")
    has_payment_page = bool(result.pay_url or result.pay_html_path or result.qr_path)
    if not has_payment_page:
        lines.append(
            "<div>本轮没有生成支付页面或二维码，请点击「打开待付款订单」"
            "或到「我的票单」继续支付。</div>"
        )
    elif order and order.channel == "wechat":
        lines.append(
            "<div>请点击下方「打开支付页面」；如果已生成二维码，也可以用微信扫码支付。"
            "支付页和二维码有时效。</div>"
        )
    elif order and order.channel == "alipay":
        lines.append("<div>请点击下方「打开支付页面」完成支付。</div>")
    if order:
        lines.append(f"<div>支付方式：{_e(PAY_CHANNELS.get(order.channel, order.channel))}</div>")
    lines.append(
        f"<div>结果可登录 CPP 后在「我的票单」查看："
        f"<a href='{_e(USER_TICKETS_URL)}' target='_blank'>打开我的票单</a></div>"
    )
    lines.append("</div>")
    return "".join(lines)


def _task_panel_html(snapshot: Any) -> str:
    configs = getattr(snapshot, "configs", []) or []
    results = getattr(snapshot, "results", []) or []
    if not configs:
        return ""
    rows: list[str] = []
    for index, config in enumerate(configs):
        result = results[index] if index < len(results) else None
        if result is None:
            status = "运行中 / 等待"
            order = ""
        elif result.success:
            status = "✅ 成功"
            order = f"订单 {result.order_id}" if result.order_id else "订单已创建"
        elif result.state == "stopped":
            status = "⏹ 已停止"
            order = ""
        elif result.state == "blocked":
            status = "⛔ 需要人工处理"
            order = ""
        elif result.state == "uncertain":
            status = "⚠️ 结果不确定"
            order = ""
        else:
            status = "❌ 失败"
            order = ""
        rows.append(
            "<tr>"
            f"<td>{index + 1}</td>"
            f"<td>{_e(config.event_name or config.event_id)}</td>"
            f"<td>{_e(config.ticket_name or config.ticket_type_id)}</td>"
            f"<td>{config.count}</td>"
            f"<td>{_e(config.square or '-')}</td>"
            f"<td>{status}</td>"
            f"<td>{_e(order)}</td>"
            "</tr>"
        )
    return (
        "<div class='cpp-task-panel'>"
        "<table><thead><tr>"
        "<th>#</th><th>活动</th><th>票档</th><th>数量</th><th>场次</th><th>状态</th><th>订单</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


def _poll_run() -> tuple[str, str, str, Any, Any, Any, str]:
    snapshot = RUNNER.snapshot()
    result = snapshot.result
    qr_image = gr.update(visible=False)
    pay_button = gr.update(visible=False)
    order_button = gr.update(visible=False)
    if result and result.success:
        if result.qr_path and Path(result.qr_path).is_file():
            qr_image = gr.update(value=result.qr_path, visible=True)
        if result.pay_url or (result.pay_html_path and Path(result.pay_html_path).is_file()):
            pay_button = gr.update(visible=True)
        if result.order_id:
            order_button = gr.update(visible=True)
    return (
        _status_html(snapshot.state, result),
        _result_html(result),
        snapshot.logs,
        qr_image,
        pay_button,
        order_button,
        _task_panel_html(snapshot),
    )


def _open_pay_page() -> str:
    result = RUNNER.snapshot().result
    if not result or not (result.pay_url or result.pay_html_path):
        return (
            "⚠️ 当前没有可打开的支付页面。"
            "支付页只会在**本轮成功下单后**生成；"
            "如果你已经下过单，请到 CPP「我的票单」继续支付。"
        )
    if result.pay_url:
        webbrowser.open(result.pay_url)
        return "已尝试用默认浏览器打开支付页面；如果没有弹出，请到 CPP「我的票单」继续支付。"
    path = Path(result.pay_html_path)
    if not path.is_file():
        return "⚠️ 付款页文件不存在，可能已过期；请到 CPP「我的票单」继续支付。"
    webbrowser.open(path.resolve().as_uri())
    return "已尝试用默认浏览器打开支付页面；如果没有弹出，请到 CPP「我的票单」继续支付。"


def _open_order_page() -> str:
    result = RUNNER.snapshot().result
    if not result or not result.order_detail_url:
        return (
            "⚠️ 当前没有可打开的订单。"
            "订单按钮只会在**本轮成功下单后**出现；如需查看旧订单，请打开 CPP「我的票单」。"
        )
    webbrowser.open(result.order_detail_url)
    return "已尝试在默认浏览器打开订单页面。"


def _clear_payment_ui() -> tuple[Any, Any, Any, Any, str]:
    """Hide payment artifacts from the previous run when a new run starts."""

    return (
        gr.update(value=None, visible=False),
        gr.update(visible=False),
        gr.update(visible=False),
        "",
        "",
    )


# ---------------------------------------------------------------------------
# guide
# ---------------------------------------------------------------------------
def _guide_markdown() -> str:
    data_path = _e(STORE.root)
    return f"""
## 使用步骤

1. **登录**：在「账号登录」使用账号密码或短信验证码登录；如果触发人机验证，可先在浏览器
   打开 [{LOGIN_URL}]({LOGIN_URL}) 登录，再从开发者工具复制 Cookie（至少包含
   `token` 和 `JSESSIONID`）导入。也可以在 APP 里登录后导出 Cookie。
   - 可选：展开「余票查询账号」，用另一个账号登录或导入 Cookie。配置后开售前刷新、快刷
     刷新和蹲余票轮询都走查询账号，下单账号只负责下单、查订单和支付；不配置就用下单账号。
2. **加载活动**：在「活动与票档」粘贴 CPP 活动链接或活动 ID，点击「加载活动与票档」。
   支持形如 `https://cp.allcpp.cn/#/ticket/detail?event=7454` 或
   `https://www.allcpp.cn/allcpp/event/eventMain.do?eventMainId=7454` 的链接。
3. **选择票档与购票人**：选择票档和数量，刷新并勾选实名购票人。需要实名的票档，
   勾选人数必须等于购票数量；开售后通常不能修改观演人。确认后可在本页底部点击
   「导出当前配置（JSON）」保存一份配置。
4. **开始抢票**：确认开售时间（自动从票档信息填入，按北京时间 UTC+8 解释），
   选择支付方式后点击「开始抢票」。也可以在「开始抢票」页顶部导入之前导出的 JSON 配置，
   导入后先核对概要，再点击开始。
5. **多任务 / 冲突组**：在「开始抢票」页用「将当前配置加入队列」添加多个配置，
   再点「开始队列」。同一活动同一场次（DAY1/DAY2）的任务会互相排斥：任意一个成功后，
   其余自动停止；不同场次可以并行。总票数上限为 0 表示不限。
6. **支付**：成功后界面会显示订单号与支付信息。点击「打开支付页面」，或勾选
   「成功后自动打开支付页面」；微信支付也会生成二维码。**本工具不会自动付款。**

## 两阶段 / 蹲余票

- **开售瞬间直接下单重试（默认勾选）**：到达开售时间后先按「快刷/重试间隔」快刷；
  超过「快刷时长」仍未中，自动转入蹲余票模式，按「蹲余票间隔」查询余票，发现余票后
  恢复全速。取消勾选后则从一开始就蹲余票。
- 蹲余票查询遇到网络、解析或限流错误会退避并继续，不会因为一次异常结束任务。
- 轮询和重试都带随机抖动，避免多任务同一时刻齐射。
- 开售前会定时刷新票档/开售时间；快刷过程中也会周期性刷新票档数据。
- 「开售瞬间直接下单重试」与「先查余票」可以在任务队列里混用。

## 重要提醒

- 本工具是非官方辅助工具，仅供个人学习与自用；不得用于代抢、倒卖、商业化或违法用途。
  使用前请确认遵守 AllCPP 与活动主办方的规则。
- **不会绕过校验**：遇到人机校验、答题、限流或账号风控时，工具会停止并提示人工处理；
  请到官网/App 完成验证后再试。
- 下单成功后请在订单关闭前自行付款；支付二维码/链接有时效。
- 请求频率越高不等于越稳。默认快刷间隔 {DEFAULT_INTERVAL_MS}ms，蹲余票默认 1000ms；
  请根据网络情况适当调整。多任务、冲突组与总票数上限在「开始抢票」页设置。
- 通知设置支持 Server酱、Bark、PushPlus、Telegram 和通用 Webhook；通知失败不会影响订单。
- 如果下单请求发生网络中断或返回不确定结果，程序会停止重试，避免重复订单；请先到
  「我的票单 → 待付款」核实。
- 登录态与配置只保存在本机：`{data_path}`。Cookie、token 等同于账号密码，请勿分享。
  查询账号的 Cookie 单独保存在同一目录下，也只会用于查询票档。
- 部分活动要求账号先完成答题、实名认证或在 APP 中添加购票人；这些步骤需在官方渠道完成。
- 活动接口可能随平台更新而变化。

## 常见问题

- **提示登录态失效**：重新登录或重新导入 Cookie；Cookie 过期时间由平台决定。
- **加载活动失败**：确认活动 ID 和链接正确；若是新活动，可能尚未公布票档。
- **没有购票人**：先在 CPP 官网/App 的「购票人管理」中添加实名信息，再点击刷新。
- **下单提示需要实名**：勾选人数与购票数量不一致，或账号未添加所需观演人。
- **需要答题**：请先到 CPP 官网/App 完成答题，账号状态变为正式用户后再抢票。
- **支付页打不开**：到 CPP「我的票单 → 待付款」继续支付；如果工具提示“没有可打开的支付页面”，
  说明本轮还没有生成成功的支付会话。

## 关于

本项目基于 [biliTickerBuy](https://github.com/mikumifa/biliTickerBuy) 及其 fork `b_ticket`
的界面与打包思路，并参考 `xiaomang-ticket` 的跨平台结构重构为 AllCPP 同人站版本。
"""


# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------
def ui_cmd(
    *,
    server_name: str = "127.0.0.1",
    server_port: int = 17880,
    inbrowser: bool = True,
) -> None:
    """Build and launch the Gradio interface."""

    settings = STORE.load_settings()
    initial_event = str(settings.get("event") or "")
    initial_quantity = int(settings.get("quantity") or 1)
    initial_interval = int(settings.get("interval_ms") or DEFAULT_INTERVAL_MS)
    initial_duration = int(settings.get("duration_minutes") or DEFAULT_DURATION_MINUTES)
    initial_channel = str(settings.get("payment_channel") or "wechat")
    initial_start_time = str(settings.get("start_time") or "")
    initial_fast_phase = float(
        settings.get("fast_phase_minutes", 3.0)
        if settings.get("fast_phase_minutes") is not None
        else 3.0
    )
    initial_camping_interval = int(settings.get("camping_interval_ms") or 1000)
    initial_auto_switch = bool(settings.get("auto_switch_to_camping", True))
    initial_max_tickets = int(settings.get("max_tickets") or 0)
    initial_auto_open_payment = bool(settings.get("auto_open_payment", False))
    initial_queue = settings.get("queue") if isinstance(settings.get("queue"), list) else []
    notify_settings = settings.get("notify") if isinstance(settings.get("notify"), dict) else {}
    icon_path = resource_path("assets", "icon.png")
    favicon = str(icon_path) if icon_path.is_file() else None
    asset_styles = resource_path("assets", "style.css")

    with gr.Blocks(title=APP_NAME) as demo:
        gr.HTML(_hero_html())
        with gr.Tabs(elem_id="cpp-main-tabs", elem_classes="cpp-top-tabs"):
            # ------------------------------------------------------------------
            with gr.Tab("账号登录", id="account"):
                with gr.Column(elem_classes=["cpp-panel"]):
                    gr.Markdown("### 当前账号")
                    account_html = gr.HTML(_account_html())
                    gr.Markdown(
                        "登录态只保存在本机凭据文件中，不会上传到第三方服务。"
                        "请勿分享 Cookie/token，也不要在公共电脑上保存。"
                    )
                    with gr.Row():
                        with gr.Column(scale=1):
                            gr.Markdown("#### 账号密码登录")
                            login_account = gr.Textbox(
                                label="手机号 / 邮箱 / 账号",
                                placeholder="用于登录 AllCPP 的账号",
                            )
                            login_password = gr.Textbox(
                                label="密码",
                                type="password",
                                placeholder="AllCPP 登录密码",
                            )
                            password_button = gr.Button(
                                "账号密码登录",
                                variant="primary",
                                elem_classes="cpp-primary-btn",
                            )
                        with gr.Column(scale=1):
                            gr.Markdown("#### 短信验证码登录")
                            sms_phone = gr.Textbox(
                                label="手机号",
                                placeholder="中国大陆手机号",
                            )
                            with gr.Row():
                                sms_code = gr.Textbox(label="验证码", placeholder="6 位验证码")
                                send_sms_button = gr.Button("发送验证码", variant="secondary")
                            sms_login_button = gr.Button(
                                "验证码登录",
                                variant="primary",
                                elem_classes="cpp-primary-btn",
                            )
                    password_feedback = gr.Markdown("")
                    sms_feedback = gr.Markdown("")

                    with gr.Accordion("导入浏览器 Cookie（登录受限时使用）", open=False):
                        gr.Markdown(
                            f"先在浏览器登录 [{LOGIN_URL}]({LOGIN_URL})，"
                            "打开开发者工具 → Application/Storage → Cookies → `cp.allcpp.cn`，"
                            "复制 `token` 与 `JSESSIONID`。也可以直接粘贴整段 `Cookie` 请求头。"
                        )
                        cookie_input = gr.Textbox(
                            label="Cookie 字符串",
                            placeholder="token=...; JSESSIONID=...",
                            lines=3,
                        )
                        import_cookie_button = gr.Button(
                            "导入并校验 Cookie",
                            variant="primary",
                            elem_classes="cpp-primary-btn",
                        )
                        cookie_feedback = gr.Markdown("")

                    with gr.Row():
                        logout_button = gr.Button("退出登录", variant="secondary")

                    gr.Markdown("### 登录态文件（跨设备迁移）")
                    with gr.Row():
                        export_login_button = gr.Button("导出登录态", variant="secondary")
                        import_login_file = gr.File(
                            label="导入登录态（JSON）",
                            file_types=[".json"],
                            type="filepath",
                            scale=2,
                        )
                    export_login_file = gr.File(
                        label="导出的登录态文件",
                        visible=False,
                    )
                    login_file_feedback = gr.Markdown(
                        "登录态文件包含 Cookie/token，等同于账号密码。仅限本人可信设备之间迁移，"
                        "勿分享；导入时会先向 AllCPP 校验。"
                    )
                    with gr.Accordion("余票查询账号（可选，与下单账号分开）", open=False):
                        gr.Markdown(
                            "配置一个只负责查询余票的账号：开售前刷新、快刷刷新和蹲余票轮询都走它，"
                            "下单、查订单和支付仍使用上面的下单账号。不配置时使用下单账号查询。"
                        )
                        query_account_html = gr.HTML(_query_account_html())
                        with gr.Row():
                            query_account = gr.Textbox(
                                label="查询账号（手机号 / 邮箱 / 账号）",
                                placeholder="用于查询票档的另一个账号",
                                scale=2,
                            )
                            query_password = gr.Textbox(
                                label="查询账号密码",
                                type="password",
                                placeholder="查询账号登录密码",
                                scale=2,
                            )
                            query_login_button = gr.Button(
                                "登录查询账号",
                                variant="secondary",
                            )
                        query_feedback = gr.Markdown("")
                        with gr.Accordion("导入查询账号 Cookie", open=False):
                            gr.Markdown(
                                "如查询账号只方便短信登录，可在另一个浏览器登录它后复制 "
                                "`token=...; JSESSIONID=...`；该账号只用于查询票档。"
                            )
                            query_cookie_input = gr.Textbox(
                                label="查询账号 Cookie 字符串",
                                placeholder="token=...; JSESSIONID=...",
                                lines=3,
                            )
                            query_import_cookie_button = gr.Button(
                                "导入并校验查询账号 Cookie",
                                variant="secondary",
                            )
                        query_logout_button = gr.Button(
                            "清除查询账号",
                            variant="secondary",
                        )

            # ------------------------------------------------------------------
            with gr.Tab("活动与票档", id="event"):
                with gr.Column(elem_classes=["cpp-panel"]):
                    gr.Markdown("### 加载活动")
                    with gr.Row():
                        event_input = gr.Textbox(
                            label="CPP 活动链接 / 活动 ID",
                            value=initial_event,
                            placeholder="7454 或 https://cp.allcpp.cn/#/ticket/detail?event=7454",
                            scale=3,
                        )
                        load_button = gr.Button(
                            "加载活动与票档",
                            variant="primary",
                            elem_classes="cpp-primary-btn",
                        )
                    event_feedback = gr.Markdown("")
                    event_info = gr.HTML(
                        "<div class='cpp-event-card cpp-event-card--empty'>"
                        "尚未加载活动。粘贴活动链接或 ID 后点击「加载活动与票档」。"
                        "</div>"
                    )
                    gr.Markdown("### 票档与购票人")
                    with gr.Row():
                        ticket_dropdown = gr.Dropdown(
                            label="票档",
                            choices=[],
                            value=None,
                            interactive=True,
                            scale=3,
                        )
                        quantity = gr.Number(
                            label="购买数量",
                            value=initial_quantity,
                            minimum=1,
                            maximum=4,
                            precision=0,
                            scale=1,
                        )
                    ticket_note = gr.HTML("")
                    with gr.Row():
                        purchaser_dropdown = gr.CheckboxGroup(
                            label="实名购票人（按选择顺序使用）",
                            choices=[],
                            value=[],
                            scale=4,
                        )
                        refresh_purchasers_button = gr.Button(
                            "刷新购票人",
                            variant="secondary",
                            scale=1,
                        )
                    purchaser_info = gr.Markdown("登录后可读取常用购票人。")
                    tickets_state = gr.State({})
                    gr.Markdown(
                        "<div class='cpp-note'>加载活动后，请在票档下拉框中选择票档。"
                        "票档余票与开售信息来自 AllCPP；当需要实名时，勾选人数必须等于购买数量。</div>"
                    )
                    gr.Markdown("### 导出配置")
                    with gr.Row():
                        export_config_button = gr.Button(
                            "导出当前配置（JSON）",
                            variant="secondary",
                        )
                        export_config_file = gr.File(
                            label="导出的配置",
                            visible=False,
                        )
                    export_config_feedback = gr.Markdown(
                        "导出当前活动、票档、数量、购票人 ID 与开售/重试设置，"
                        "方便备份或换机使用。配置不包含登录 Cookie/token。"
                    )

            # ------------------------------------------------------------------
            with gr.Tab("开始抢票", id="run"):
                with gr.Column(elem_classes=["cpp-panel"]):
                    gr.Markdown("### 导入抢票配置")
                    with gr.Row():
                        import_config_file = gr.File(
                            label="导入抢票配置（JSON）",
                            file_types=[".json"],
                            type="filepath",
                            scale=2,
                        )
                        import_config_summary = gr.Markdown(
                            "选择从「活动与票档」导出的 JSON 配置文件。导入后会回填活动、票档、"
                            "数量、购票人、开售时间与重试设置，**不会自动开始抢票**。",
                            scale=3,
                        )
                    import_config_feedback = gr.Markdown("")
                    gr.Markdown("### 任务队列（多任务 / 冲突组）")
                    with gr.Row():
                        add_queue_button = gr.Button(
                            "将当前配置加入队列",
                            variant="secondary",
                        )
                        start_queue_button = gr.Button(
                            "开始队列",
                            variant="primary",
                            elem_classes="cpp-primary-btn",
                        )
                        clear_queue_button = gr.Button("清空队列", variant="secondary")
                    task_queue_state = gr.State(list(initial_queue))
                    queue_summary = gr.Markdown(_queue_summary(initial_queue))
                    queue_feedback = gr.Markdown(
                        "队列里的任务会保留下单时的票档、购票人和开售设置；"
                        "加入后再改上方字段，不会自动更新已加入的任务。"
                    )
                    gr.Markdown("### 开售与重试设置")
                    with gr.Row():
                        start_time_input = gr.Textbox(
                            label="开售时间（北京时间）",
                            value=initial_start_time,
                            placeholder="2026-12-23 18:00:00；留空则使用票档开售时间或立即运行",
                            scale=2,
                        )
                        interval_input = gr.Number(
                            label="快刷/重试间隔（毫秒）",
                            value=initial_interval,
                            minimum=250,
                            maximum=5000,
                            precision=0,
                        )
                        duration_input = gr.Number(
                            label="最长运行（分钟）",
                            value=initial_duration,
                            minimum=1,
                            maximum=MAX_DURATION_MINUTES,
                            precision=0,
                        )
                    with gr.Row():
                        payment_channel_input = gr.Radio(
                            label="支付方式",
                            choices=[
                                ("微信支付（H5/扫码）", "wechat"),
                                ("支付宝", "alipay"),
                            ],
                            value=initial_channel if initial_channel in PAY_CHANNELS else "wechat",
                        )
                        submit_at_start_input = gr.Checkbox(
                            label="开售瞬间直接下单重试",
                            value=bool(settings.get("submit_at_start", True)),
                            info="勾选后到达开售时间直接提交订单；取消勾选则先查余票，有票才下单。",
                        )
                    with gr.Row():
                        fast_phase_input = gr.Number(
                            label="快刷时长（分钟）",
                            value=initial_fast_phase,
                            minimum=0,
                            maximum=60,
                            precision=1,
                        )
                        camping_interval_input = gr.Number(
                            label="蹲余票间隔（毫秒）",
                            value=initial_camping_interval,
                            minimum=500,
                            maximum=10000,
                            precision=0,
                        )
                        max_tickets_input = gr.Number(
                            label="总票数上限（0=不限）",
                            value=initial_max_tickets,
                            minimum=0,
                            maximum=100,
                            precision=0,
                        )
                        auto_switch_input = gr.Checkbox(
                            label="快刷后自动转入蹲余票",
                            value=initial_auto_switch,
                            info="未抢到时降低频率继续监控，发现余票再恢复全速。",
                        )
                    auto_open_payment_input = gr.Checkbox(
                        label="成功后自动打开支付页面",
                        value=initial_auto_open_payment,
                        info="下单成功后尝试用默认浏览器打开支付页；无支付页时打开我的票单。",
                    )
                    with gr.Accordion("通知设置（可选）", open=False):
                        gr.Markdown(
                            "抢票成功后推送通知。所有渠道都是可选；通知失败不会影响已生成的订单。"
                        )
                        with gr.Row():
                            notify_serverchan = gr.Textbox(
                                label="Server酱 SendKey",
                                value=str(notify_settings.get("serverchan") or ""),
                                type="password",
                            )
                            notify_bark = gr.Textbox(
                                label="Bark URL / Key",
                                value=str(notify_settings.get("bark") or ""),
                                type="password",
                            )
                            notify_pushplus = gr.Textbox(
                                label="PushPlus Token",
                                value=str(notify_settings.get("pushplus") or ""),
                                type="password",
                            )
                        with gr.Row():
                            notify_telegram_token = gr.Textbox(
                                label="Telegram Bot Token",
                                value=str(notify_settings.get("telegram_token") or ""),
                                type="password",
                            )
                            notify_telegram_chat = gr.Textbox(
                                label="Telegram Chat ID",
                                value=str(notify_settings.get("telegram_chat") or ""),
                            )
                            notify_webhook = gr.Textbox(
                                label="通用 Webhook URL",
                                value=str(notify_settings.get("webhook") or ""),
                            )
                    with gr.Row():
                        start_button = gr.Button(
                            "开始抢票",
                            variant="primary",
                            size="lg",
                            elem_classes="cpp-primary-btn",
                        )
                        stop_button = gr.Button(
                            "停止",
                            variant="stop",
                            size="lg",
                            elem_classes="cpp-stop-btn",
                        )
                    run_feedback = gr.Markdown("")
                    gr.Markdown(
                        "<div class='cpp-warning'>开售时间按北京时间（UTC+8）计算。"
                        "下单成功后本工具会停止继续下单并显示支付信息；本工具不会自动付款。"
                        "如果下单请求结果不确定，程序会停止以免重复下单。</div>"
                    )
                run_status = gr.HTML(_status_html("idle", None))
                result_html = gr.HTML("")
                task_panel = gr.HTML("")
                with gr.Row():
                    qr_image = gr.Image(
                        label="微信支付二维码",
                        type="filepath",
                        visible=False,
                        height=320,
                        elem_classes="cpp-qr",
                    )
                    open_pay_button = gr.Button(
                        "打开支付页面",
                        variant="primary",
                        visible=False,
                        elem_classes="cpp-primary-btn",
                    )
                    open_order_button = gr.Button(
                        "打开待付款订单",
                        variant="secondary",
                        visible=False,
                    )
                payment_feedback = gr.Markdown(
                    "支付页只会在**本轮成功下单后**生成；旧订单请使用 CPP「我的票单」。"
                )
                with gr.Column(elem_classes=["cpp-panel"]):
                    gr.Markdown("### 运行日志")
                    log_box = gr.Textbox(
                        label="",
                        value="",
                        lines=16,
                        max_lines=24,
                        interactive=False,
                        autoscroll=True,
                        elem_classes="cpp-log",
                        show_label=False,
                    )

            # ------------------------------------------------------------------
            with gr.Tab("使用说明", id="guide"):
                gr.Markdown(_guide_markdown(), elem_classes="cpp-tips")

        gr.HTML(
            "<div class='cpp-footer'>"
            "CPP抢票助手 · 非官方工具 · 仅供个人学习与自用 · "
            "请遵守平台规则和当地法律"
            "</div>"
        )

        # ------------------------------------------------------------------
        # event wiring
        # ------------------------------------------------------------------
        password_button.click(
            fn=_login_password,
            inputs=[login_account, login_password],
            outputs=[account_html, password_feedback, login_password],
        )
        send_sms_button.click(
            fn=_send_sms,
            inputs=[sms_phone],
            outputs=[sms_feedback],
        )
        sms_login_button.click(
            fn=_login_sms,
            inputs=[sms_phone, sms_code],
            outputs=[account_html, sms_feedback, sms_code],
        )
        import_cookie_button.click(
            fn=_import_cookie,
            inputs=[cookie_input],
            outputs=[account_html, cookie_feedback, cookie_input],
        )
        logout_button.click(
            fn=_logout,
            inputs=None,
            outputs=[
                account_html,
                password_feedback,
                purchaser_dropdown,
                purchaser_info,
            ],
        )
        export_login_button.click(
            fn=_export_login_state,
            inputs=None,
            outputs=[export_login_file, login_file_feedback],
        )
        import_login_file.change(
            fn=_import_login_file,
            inputs=[import_login_file],
            outputs=[account_html, login_file_feedback],
        )
        query_login_button.click(
            fn=_query_login_password,
            inputs=[query_account, query_password],
            outputs=[query_account_html, query_feedback, query_password],
        )
        query_import_cookie_button.click(
            fn=_query_import_cookie,
            inputs=[query_cookie_input],
            outputs=[query_account_html, query_feedback, query_cookie_input],
        )
        query_logout_button.click(
            fn=_query_logout,
            inputs=None,
            outputs=[query_account_html, query_feedback],
        )

        load_button.click(
            fn=_load_event,
            inputs=[
                event_input,
                ticket_dropdown,
                quantity,
                purchaser_dropdown,
            ],
            outputs=[
                event_info,
                ticket_dropdown,
                quantity,
                start_time_input,
                purchaser_dropdown,
                ticket_note,
                tickets_state,
                purchaser_info,
                event_feedback,
            ],
        )
        event_input.submit(
            fn=_load_event,
            inputs=[
                event_input,
                ticket_dropdown,
                quantity,
                purchaser_dropdown,
            ],
            outputs=[
                event_info,
                ticket_dropdown,
                quantity,
                start_time_input,
                purchaser_dropdown,
                ticket_note,
                tickets_state,
                purchaser_info,
                event_feedback,
            ],
        )
        ticket_dropdown.change(
            fn=_on_ticket_change,
            inputs=[ticket_dropdown, quantity, tickets_state],
            outputs=[ticket_note, quantity, start_time_input],
        )
        refresh_purchasers_button.click(
            fn=_refresh_purchasers,
            inputs=[event_input, ticket_dropdown, purchaser_dropdown],
            outputs=[purchaser_dropdown, purchaser_info],
        )
        export_config_button.click(
            fn=_export_config,
            inputs=[
                event_input,
                ticket_dropdown,
                quantity,
                purchaser_dropdown,
                start_time_input,
                interval_input,
                duration_input,
                payment_channel_input,
                submit_at_start_input,
                fast_phase_input,
                camping_interval_input,
                auto_switch_input,
                max_tickets_input,
                auto_open_payment_input,
                tickets_state,
            ],
            outputs=[export_config_file, export_config_feedback],
        )
        import_config_file.change(
            fn=_import_config,
            inputs=[import_config_file],
            outputs=[
                event_input,
                event_info,
                ticket_dropdown,
                quantity,
                start_time_input,
                purchaser_dropdown,
                ticket_note,
                tickets_state,
                purchaser_info,
                event_feedback,
                interval_input,
                duration_input,
                payment_channel_input,
                submit_at_start_input,
                fast_phase_input,
                camping_interval_input,
                auto_switch_input,
                max_tickets_input,
                auto_open_payment_input,
                import_config_feedback,
                import_config_summary,
            ],
        )

        add_queue_button.click(
            fn=_add_to_queue,
            inputs=[
                event_input,
                ticket_dropdown,
                quantity,
                purchaser_dropdown,
                start_time_input,
                interval_input,
                duration_input,
                payment_channel_input,
                submit_at_start_input,
                fast_phase_input,
                camping_interval_input,
                auto_switch_input,
                max_tickets_input,
                auto_open_payment_input,
                tickets_state,
                task_queue_state,
            ],
            outputs=[task_queue_state, queue_summary, queue_feedback],
        )
        clear_queue_button.click(
            fn=_clear_queue,
            inputs=[task_queue_state],
            outputs=[task_queue_state, queue_summary, queue_feedback],
        )
        start_queue_button.click(
            fn=_start_queue,
            inputs=[
                task_queue_state,
                max_tickets_input,
                notify_serverchan,
                notify_bark,
                notify_pushplus,
                notify_telegram_token,
                notify_telegram_chat,
                notify_webhook,
            ],
            outputs=[run_feedback],
        ).then(
            fn=_clear_payment_ui,
            inputs=None,
            outputs=[
                qr_image,
                open_pay_button,
                open_order_button,
                result_html,
                payment_feedback,
            ],
        )
        start_button.click(
            fn=_on_start,
            inputs=[
                event_input,
                ticket_dropdown,
                quantity,
                purchaser_dropdown,
                start_time_input,
                interval_input,
                duration_input,
                payment_channel_input,
                submit_at_start_input,
                fast_phase_input,
                camping_interval_input,
                auto_switch_input,
                max_tickets_input,
                auto_open_payment_input,
                notify_serverchan,
                notify_bark,
                notify_pushplus,
                notify_telegram_token,
                notify_telegram_chat,
                notify_webhook,
                tickets_state,
            ],
            outputs=[run_feedback],
        ).then(
            fn=_clear_payment_ui,
            inputs=None,
            outputs=[
                qr_image,
                open_pay_button,
                open_order_button,
                result_html,
                payment_feedback,
            ],
        )
        stop_button.click(
            fn=_on_stop,
            inputs=None,
            outputs=[run_feedback],
        )
        open_pay_button.click(
            fn=_open_pay_page,
            inputs=None,
            outputs=[payment_feedback],
        )
        open_order_button.click(
            fn=_open_order_page,
            inputs=None,
            outputs=[payment_feedback],
        )

        timer = gr.Timer(0.7, active=True)
        timer.tick(
            fn=_poll_run,
            inputs=None,
            outputs=[
                run_status,
                result_html,
                log_box,
                qr_image,
                open_pay_button,
                open_order_button,
                task_panel,
            ],
            show_progress="hidden",
        )
        demo.load(
            fn=_account_html,
            inputs=None,
            outputs=[account_html],
            show_progress="hidden",
        )
        demo.load(
            fn=_query_account_html,
            inputs=None,
            outputs=[query_account_html],
            show_progress="hidden",
        )

    if hasattr(demo, "_queue") and demo._queue is not None:
        demo._queue.sleep_when_free = 0.05
        demo._queue.progress_update_sleep_when_free = 0.1

    allowed_paths = [str(STORE.root)]
    demo.queue(default_concurrency_limit=8)
    demo.launch(
        inbrowser=inbrowser,
        server_name=server_name,
        server_port=server_port,
        allowed_paths=allowed_paths,
        footer_links=[],
        favicon_path=favicon,
        css_paths=[asset_styles],
        quiet=True,
        prevent_thread_lock=True,
    )
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        loguru.logger.info("收到 Ctrl+C，正在退出")
        demo.close()


__all__ = ["ui_cmd"]
