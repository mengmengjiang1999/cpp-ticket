"""Ticket-grabbing orchestration for AllCPP.

The runner deliberately separates safe retries from requests that may have
created an order.  When a purchase request has an uncertain outcome (for
example a read timeout after the request was sent), it stops and asks the user
to inspect the order list instead of resubmitting, which avoids accidental
duplicate orders.

The execution model mirrors the useful parts of the Bilibili helper: a fast
phase, a camping/restock phase with resilient polling, retry backoff with
jitter, and support for shared conflict-group coordination across tasks.
"""

from __future__ import annotations

import random
import threading
import time
import webbrowser
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import qrcode

from .client import CppClient
from .constants import USER_TICKETS_URL
from .coordinator import TaskCoordinator
from .exceptions import (
    CppApiError,
    CppAuthError,
    CppChallengeError,
    CppError,
    CppExistingOrderError,
    CppLimitError,
    CppNetworkError,
    CppNotStartedError,
    CppProtocolError,
    CppRateLimitError,
    CppSoldOutError,
)
from .failure import (
    CHALLENGE,
    EXISTING_ORDER,
    RATE_LIMIT,
    TERMINAL,
    classify_message,
)
from .models import (
    Credentials,
    OrderReceipt,
    RunConfig,
    RunResult,
    TicketType,
    parse_time_ms,
)
from .notify import NotifierConfig
from .store import CredentialStore

CN_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
MAX_LOG_LINES = 800
LOG_THROTTLE_SECONDS = 2.0
PRESALE_REFRESH_SECONDS = 30.0
FAST_REFRESH_SECONDS = 20.0


def now_text() -> str:
    return datetime.now(CN_TZ).strftime("%H:%M:%S")


def parse_start_time(value: str | None) -> float | None:
    """Parse a Beijing-time datetime into epoch milliseconds."""

    text = str(value or "").strip()
    if not text:
        return None
    parsed = parse_time_ms(text)
    if parsed is None:
        raise ValueError("开售时间格式不正确，请使用 2026-12-31 20:00:00")
    return float(parsed)


def _format_epoch_ms(value: float | int | None) -> str:
    if not value:
        return ""
    return datetime.fromtimestamp(float(value) / 1000, CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


@dataclass(slots=True)
class RunnerSnapshot:
    state: str
    logs: str
    result: RunResult | None
    results: list[RunResult | None] = field(default_factory=list)
    configs: list[RunConfig] = field(default_factory=list)


class TicketRunner:
    def __init__(
        self,
        config: RunConfig,
        client: CppClient,
        store: CredentialStore,
        *,
        log: Callable[[str], None],
        stop_event: threading.Event,
        coordinator: TaskCoordinator | None = None,
        query_client: CppClient | None = None,
    ) -> None:
        self.config = config.normalized()
        self.client = client
        self._query_client = query_client or client
        self._separate_query = query_client is not None and query_client is not client
        self.store = store
        self._log = log
        self._stop = stop_event
        self._coordinator = coordinator or TaskCoordinator(max_tickets=self.config.max_tickets)
        self._group_key = self.config.group_key
        self._attempts = 0
        self._last_error = ""
        self._last_error_log = 0.0
        self._ticket: TicketType | None = None
        self._event_name = ""
        self._ticket_name = ""
        self._target_ms: float | None = None
        self._auto_start = False
        self._phase = "fast"
        self._fast_until: float | None = None
        self._last_refresh = 0.0
        self._rate_streak = 0
        self._network_streak = 0
        self._poll_errors = 0

    # ------------------------------------------------------------------
    def run(self) -> RunResult:
        started = time.monotonic()
        try:
            return self._run(started)
        except CppChallengeError as exc:
            detail = str(exc)
            if "答题" in detail:
                instruction = (
                    "请到 cp.allcpp.cn 或 CPP App 完成答题，账号转为正式用户后"
                    "再重新开始。本工具不会代答。"
                )
            else:
                instruction = (
                    "请到 cp.allcpp.cn 或 CPP App 手动完成人机校验，"
                    "然后重新登录或导入最新 Cookie 后再试。本工具不会绕过验证码。"
                )
            return self._finish(
                False,
                "blocked",
                f"{detail}。{instruction}",
                started,
            )
        except CppExistingOrderError as exc:
            return self._finish(False, "failed", str(exc), started)
        except CppAuthError as exc:
            return self._finish(False, "failed", str(exc), started)
        except CppLimitError as exc:
            return self._finish(False, "failed", str(exc), started)
        except CppNetworkError as exc:
            if exc.uncertain:
                return self._finish(
                    False,
                    "uncertain",
                    f"{exc}。下单请求结果不确定，为避免重复下单已停止；"
                    "请立即到「我的票单 → 待付款」核实。",
                    started,
                    uncertain=True,
                )
            return self._finish(False, "failed", str(exc), started)
        except CppError as exc:
            return self._finish(False, "failed", str(exc), started)
        except Exception as exc:  # pragma: no cover - last-resort UI safety
            self._log(f"未预期错误：{type(exc).__name__}: {exc}")
            return self._finish(False, "failed", f"运行失败：{exc}", started)

    # ------------------------------------------------------------------
    def _finish(
        self,
        success: bool,
        state: str,
        message: str,
        started: float,
        *,
        order: OrderReceipt | None = None,
        qr_path: str = "",
        pay_url: str = "",
        pay_html_path: str = "",
        uncertain: bool = False,
    ) -> RunResult:
        return RunResult(
            success=success,
            state=state,
            message=message,
            order=order,
            qr_path=qr_path,
            pay_url=pay_url,
            pay_html_path=pay_html_path,
            elapsed_seconds=time.monotonic() - started,
            attempts=self._attempts,
            uncertain=uncertain,
        )

    def _finish_success(
        self,
        receipt: OrderReceipt,
        started: float,
        *,
        message: str,
    ) -> RunResult:
        if receipt.order_id and not (receipt.pay_url or receipt.pay_html or receipt.order_code):
            try:
                fallback = self.client.pay_again(
                    receipt.order_id,
                    event_id=self.config.event_id,
                    count=self.config.count,
                    ticket_price=(self._ticket.price if self._ticket else 0),
                    channel=receipt.channel,
                )
                if fallback.pay_url or fallback.pay_html or fallback.order_code:
                    receipt = OrderReceipt(
                        channel=receipt.channel,
                        order_id=receipt.order_id,
                        order_code=fallback.order_code or receipt.order_code,
                        pay_url=fallback.pay_url or receipt.pay_url,
                        pay_html=fallback.pay_html or receipt.pay_html,
                        message=receipt.message or fallback.message,
                        raw=receipt.raw,
                    )
            except CppError as exc:
                self._log(f"已有订单支付页兜底失败，请到「我的票单」支付：{exc}")
        qr_path, pay_html_path = self._prepare_payment(receipt)
        self._maybe_auto_open_payment(receipt, pay_html_path)
        if receipt.channel == "wechat" and (receipt.order_code or receipt.pay_url):
            self._log("下单成功，已生成微信支付二维码")
        elif receipt.channel == "alipay" and (receipt.pay_html or receipt.pay_url):
            self._log("下单成功，已生成支付宝付款页面")
        else:
            self._log("下单成功")
        if receipt.order_id:
            self._log(f"订单号：{receipt.order_id}，请在订单关闭前完成支付")
            self._verify_order(receipt.order_id)
        self._coordinator.record_win(
            self._group_key,
            order_id=receipt.order_id,
            count=self.config.count,
            event_name=self._event_name,
            ticket_name=self._ticket_name,
        )
        return self._finish(
            True,
            "success",
            message,
            started,
            order=receipt,
            qr_path=qr_path,
            pay_url=receipt.pay_url,
            pay_html_path=pay_html_path,
        )

    def _run(self, started: float) -> RunResult:
        config = self.config
        if not self.client.credentials.is_logged_in:
            raise CppAuthError("请先在「账号登录」中登录 AllCPP 账号")
        if not config.event_id or not config.ticket_type_id:
            raise CppApiError("请先加载活动并选择票档")
        if not config.count:
            raise CppApiError("购票数量无效")

        self._log("正在验证登录状态")
        self.client.sync_user()
        if self.client.credentials.account_status == 2:
            raise CppChallengeError("该账号尚未完成答题，无法购票")
        self._log(self.client.credentials.safe_summary())
        if self._separate_query:
            if not self._query_client.credentials.is_logged_in:
                raise CppAuthError("余票查询账号尚未登录，请重新导入查询账号 Cookie")
            query_name = (
                self._query_client.credentials.nickname
                or self._query_client.credentials.account
                or "独立账号"
            )
            self._log(f"余票查询账号：{query_name}（仅查询，不参与下单）")
        else:
            self._log("余票查询：使用下单账号（未配置独立查询账号）")

        self._log(f"加载活动 {config.event_id} 的票档")
        ticket_data = self.client.get_ticket_data(config.event_id)
        ticket = ticket_data.find(config.ticket_type_id)
        if ticket is None:
            raise CppApiError("所选票档已不存在，请重新加载票档")
        self._ticket = ticket
        self._event_name = config.event_name or ticket_data.event.name or ticket_data.name
        self._ticket_name = ticket.name
        initial_start_ms = float(ticket.sell_start_ms) if ticket.sell_start_ms else None
        if config.start_time:
            try:
                parsed_manual = parse_start_time(config.start_time) or 0.0
            except ValueError:
                parsed_manual = 0.0
            self._auto_start = bool(
                initial_start_ms and abs(parsed_manual - initial_start_ms) <= 1000
            )
        else:
            self._auto_start = True
        self._log(
            f"活动：{self._event_name or config.event_id}；票档：{self._ticket_name}；"
            f"单价 ¥{ticket.price_yuan}；数量 {config.count}"
        )

        if ticket.purchase_num and (ticket.purchase_num - ticket.lock_num) < config.count:
            raise CppLimitError(
                f"该票档每人限购 {ticket.purchase_num} 张，"
                f"当前已锁定/购买 {ticket.lock_num} 张，无法再买 {config.count} 张"
            )
        if ticket.realname_auth and len(config.purchaser_ids) != config.count:
            raise CppApiError(f"该票档需要实名观演人，请选择恰好 {config.count} 位购票人")
        if ticket.realname_auth and not config.purchaser_ids:
            raise CppApiError("该票档需要实名观演人，请先选择购票人")
        if len(config.purchaser_ids) > config.count:
            raise CppApiError("选择的购票人数量多于购票数量")

        self._target_ms = self._resolve_start_ms(config, ticket)
        if self._target_ms and self._target_ms > (time.time() * 1000 + 5000):
            sync = getattr(self.client, "sync_time", None)
            if callable(sync):
                try:
                    source = sync()
                    self._log(
                        f"时间校准：{source}"
                        + (
                            f"（服务器时间偏差 {self.client.server_offset:+.3f}s）"
                            if source == "ntp"
                            else "（NTP 不可用，使用系统/HTTP 时间兜底）"
                        )
                    )
                except CppError as exc:
                    self._log(f"时间校准失败，继续使用本机时间：{exc}")
        self._log(
            "计划开售时间："
            + (
                _format_epoch_ms(self._target_ms)
                if self._target_ms
                else "立即开始（未设置开售时间）"
            )
        )
        if self._target_ms:
            if self._wait_until():
                return self._finish(False, "stopped", "已停止", started)

        self._last_refresh = time.monotonic()
        self._phase = "camping" if config.skip_fast_phase else "fast"
        self._fast_until = (
            self.client.now() + max(0.0, config.fast_phase_minutes) * 60
            if self._phase == "fast"
            else None
        )
        deadline = time.monotonic() + max(1, config.duration_minutes) * 60
        if self._phase == "camping":
            self._log(f"直接进入蹲余票模式：每 {config.camping_interval_ms}ms 查询一次余票")
        else:
            self._log(
                f"开始抢票：快刷间隔 {config.interval_ms}ms，"
                f"快刷 {config.fast_phase_minutes:g} 分钟后"
                + ("自动转入蹲余票" if config.auto_switch_to_camping else "继续快刷")
                + f"，最长运行 {config.duration_minutes} 分钟"
            )

        while True:
            if self._stop.is_set():
                return self._finish(False, "stopped", "已停止", started)
            stopped_reason = self._coordinator.stop_reason(self._group_key)
            if stopped_reason:
                return self._finish(False, "stopped", stopped_reason, started)
            if time.monotonic() >= deadline:
                return self._finish(
                    False,
                    "failed",
                    self._last_error or "达到最长运行时间，仍未抢到票",
                    started,
                )

            if self._phase == "fast":
                if (
                    config.auto_switch_to_camping
                    and self._fast_until is not None
                    and self.client.now() >= self._fast_until
                ):
                    self._enter_camping()
                    continue
                self._maybe_refresh_fast()

            elif self._phase == "camping":
                if not self._poll_camping():
                    continue
                self._phase = "strike"
                self._log("蹲余票监控发现余量，转入全速抢票")

            ticket = self._ticket
            if ticket is None:
                raise CppApiError("票档数据丢失，请重新加载活动")

            try:
                receipt = self._attempt(ticket)
            except CppNotStartedError as exc:
                self._reset_backoff()
                self._note_error(str(exc) or "尚未开售")
                self._sleep_fast() if self._phase != "camping" else self._sleep_camping()
                continue
            except CppSoldOutError as exc:
                self._reset_backoff()
                self._note_error(str(exc) or "当前无票")
                self._sleep_fast() if self._phase != "camping" else self._sleep_camping()
                continue
            except CppRateLimitError as exc:
                self._note_error(f"{exc}（已退避）")
                self._backoff("rate")
                continue
            except CppExistingOrderError as exc:
                recovered = self._recover_existing_order(ticket)
                if recovered is None:
                    raise CppLimitError(str(exc)) from exc
                return self._finish_success(
                    recovered,
                    started,
                    message="发现已有未付款订单，请到「我的票单」继续支付",
                )
            except CppChallengeError:
                raise
            except CppAuthError:
                raise
            except CppLimitError:
                raise
            except CppProtocolError as exc:
                if exc.uncertain:
                    raise
                self._note_error(str(exc))
                self._backoff("network")
                continue
            except CppNetworkError as exc:
                if exc.uncertain:
                    raise
                self._note_error(str(exc))
                self._backoff("network")
                continue
            except CppApiError as exc:
                message = str(exc)
                kind = classify_message(message)
                if kind == CHALLENGE:
                    raise CppChallengeError(message) from exc
                if kind == TERMINAL:
                    raise
                if kind == RATE_LIMIT:
                    self._note_error(f"{message}（已退避）")
                    self._backoff("rate")
                    continue
                if kind == EXISTING_ORDER:
                    recovered = self._recover_existing_order(ticket)
                    if recovered is None:
                        raise CppLimitError(message) from exc
                    return self._finish_success(
                        recovered,
                        started,
                        message="发现已有未付款订单，请到「我的票单」继续支付",
                    )
                self._reset_network_backoff()
                self._note_error(message)
                self._sleep_fast() if self._phase != "camping" else self._sleep_camping()
                continue
            except CppError as exc:
                self._note_error(str(exc))
                self._sleep_fast() if self._phase != "camping" else self._sleep_camping()
                continue

            return self._finish_success(
                receipt,
                started,
                message="下单成功，请尽快完成支付",
            )

    # ------------------------------------------------------------------
    def _resolve_start_ms(self, config: RunConfig, ticket: TicketType) -> float | None:
        if config.start_time:
            return parse_start_time(config.start_time)
        return float(ticket.sell_start_ms) if ticket.sell_start_ms else None

    def _wait_until(self) -> bool:
        last_log = 0.0
        last_refresh = time.monotonic()
        while True:
            if self._stop.is_set():
                return True
            if self._target_ms is None:
                return False
            remaining = self._target_ms - self.client.now() * 1000
            if remaining <= 0:
                return False
            if time.monotonic() - last_refresh >= PRESALE_REFRESH_SECONDS:
                current = self._refresh_ticket_data()
                if current and current.sell_start_ms and self._auto_start:
                    new_start = float(current.sell_start_ms)
                    if abs(new_start - self._target_ms) > 1000:
                        self._log(
                            "开售时间更新："
                            f"{_format_epoch_ms(self._target_ms)} → "
                            f"{_format_epoch_ms(new_start)}"
                        )
                        self._target_ms = new_start
                        remaining = self._target_ms - self.client.now() * 1000
                last_refresh = time.monotonic()
            if remaining > 1000:
                if time.monotonic() - last_log >= 10:
                    self._log(f"距开售还有 {remaining / 1000:.0f} 秒")
                    last_log = time.monotonic()
                wait = min(1.0, remaining / 1000)
            else:
                wait = max(0.005, min(0.05, remaining / 1000))
            if self._stop.wait(wait):
                return True

    def _query_ticket_data(self):
        try:
            return self._query_client.get_ticket_data(self.config.event_id)
        except CppAuthError as exc:
            if self._separate_query:
                raise CppAuthError(f"余票查询账号登录已失效：{exc}") from exc
            raise
        except CppChallengeError as exc:
            if self._separate_query:
                raise CppChallengeError(f"余票查询账号需要人工校验：{exc}") from exc
            raise

    def _refresh_ticket_data(self) -> TicketType | None:
        try:
            data = self._query_ticket_data()
        except (CppAuthError, CppChallengeError):
            raise
        except CppError as exc:
            self._log(f"票档刷新失败，继续使用上次数据：{exc}")
            return None
        current = data.find(self.config.ticket_type_id)
        if current is None:
            self._log("票档刷新：所选票档暂时不在列表中")
            return None
        self._ticket = current
        if current.name:
            self._ticket_name = current.name
        if data.event.name and not self._event_name:
            self._event_name = data.event.name
        self._last_refresh = time.monotonic()
        return current

    def _maybe_refresh_fast(self) -> None:
        if time.monotonic() - self._last_refresh < FAST_REFRESH_SECONDS:
            return
        current = self._refresh_ticket_data()
        if current is not None:
            self._ticket = current

    def _enter_camping(self) -> None:
        self._phase = "camping"
        self._log(f"快刷阶段结束，转入蹲余票模式（间隔 {self.config.camping_interval_ms}ms）")

    def _poll_camping(self) -> bool:
        try:
            data = self._query_ticket_data()
        except (CppAuthError, CppChallengeError):
            raise
        except CppError as exc:
            self._poll_errors += 1
            self._note_poll(f"蹲余票查询失败：{exc}")
            self._sleep_poll_backoff()
            return False
        self._poll_errors = 0
        current = data.find(self.config.ticket_type_id)
        if current is None:
            self._note_poll("所选票档暂时不在列表中，继续蹲守")
            self._sleep_camping()
            return False
        self._ticket = current
        if current.name:
            self._ticket_name = current.name
        if not current.is_on_sale(int(self.client.now() * 1000)):
            self._note_poll("尚未开售，等待中")
            self._sleep_camping()
            return False
        if current.remainder < self.config.count:
            self._note_poll(f"余票不足（当前余票 {current.remainder}）")
            self._sleep_camping()
            return False
        return True

    def _attempt(self, ticket: TicketType) -> OrderReceipt:
        self._attempts += 1
        if self._attempts <= 3 or self._attempts % 10 == 0:
            self._log(
                f"第 {self._attempts} 次提交订单"
                + (f"（当前余票 {ticket.remainder}）" if ticket.remainder >= 0 else "")
            )
        return self.client.purchase(
            ticket,
            event_id=self.config.event_id,
            count=self.config.count,
            purchaser_ids=self.config.purchaser_ids,
            channel=self.config.payment_channel,
        )

    # ------------------------------------------------------------------
    def _sleep(self, seconds: float) -> None:
        if seconds > 0:
            self._stop.wait(seconds)

    def _jittered(self, seconds: float) -> float:
        extra = seconds * random.uniform(0.0, max(0.0, self.config.jitter_ratio))
        return max(0.0, seconds + extra)

    def _sleep_fast(self) -> None:
        self._sleep(self._jittered(self.config.interval_ms / 1000))

    def _sleep_camping(self) -> None:
        self._sleep(self._jittered(self.config.camping_interval_ms / 1000))

    def _sleep_poll_backoff(self) -> None:
        if self._poll_errors <= 0:
            self._sleep_camping()
            return
        base = max(1.0, self.config.camping_interval_ms / 1000)
        wait = min(60.0, base * (2 ** min(self._poll_errors - 1, 5)))
        self._sleep(self._jittered(wait))

    def _backoff(self, kind: str) -> None:
        if kind == "rate":
            self._rate_streak += 1
            base = max(1.0, self.config.interval_ms / 1000) * (2 ** min(self._rate_streak - 1, 4))
            self._sleep(self._jittered(min(20.0, base)))
        else:
            self._network_streak += 1
            base = max(1.0, self.config.interval_ms / 1000) * (
                2 ** min(self._network_streak - 1, 4)
            )
            self._sleep(self._jittered(min(30.0, base)))

    def _reset_backoff(self) -> None:
        self._rate_streak = 0
        self._network_streak = 0

    def _reset_network_backoff(self) -> None:
        self._network_streak = 0

    def _note_error(self, message: str) -> None:
        now = time.monotonic()
        if message != self._last_error or now - self._last_error_log >= LOG_THROTTLE_SECONDS:
            self._log(f"下单未成功：{message}")
            self._last_error = message
            self._last_error_log = now

    def _note_poll(self, message: str) -> None:
        now = time.monotonic()
        if message != self._last_error or now - self._last_error_log >= LOG_THROTTLE_SECONDS:
            self._log(message)
            self._last_error = message
            self._last_error_log = now

    # ------------------------------------------------------------------
    def _recover_existing_order(self, ticket: TicketType) -> OrderReceipt | None:
        try:
            orders = self.client.get_unpaid_orders(size=50)
        except CppError as exc:
            self._log(f"查询已有待付款订单失败：{exc}")
            return None
        expected_event = self._event_name.strip().lower()
        expected_ticket = self._ticket_name.strip().lower()
        for item in orders:
            event_name = str(item.get("eventName") or "").strip().lower()
            ticket_name = str(item.get("ticketName") or "").strip().lower()
            square = str(item.get("square") or "").strip()
            if (
                expected_event
                and event_name
                and (expected_event not in event_name and event_name not in expected_event)
            ):
                continue
            if (
                expected_ticket
                and ticket_name
                and (expected_ticket not in ticket_name and ticket_name not in expected_ticket)
            ):
                continue
            if self.config.square and square and self.config.square != square:
                continue
            order_id = int(item.get("id") or 0)
            if not order_id:
                continue
            self._log(f"找到已有未付款订单：{order_id}")
            return OrderReceipt(
                channel=self.config.payment_channel,
                order_id=order_id,
                message="已有未付款订单",
                raw=dict(item),
            )
        return None

    def _maybe_auto_open_payment(
        self,
        receipt: OrderReceipt,
        pay_html_path: str,
    ) -> None:
        if not self.config.auto_open_payment:
            return
        target = receipt.pay_url
        if not target and pay_html_path:
            target = Path(pay_html_path).resolve().as_uri()
        if not target:
            target = USER_TICKETS_URL
        try:
            webbrowser.open(target)
            self._log("已自动打开支付/订单页面")
        except Exception as exc:  # noqa: BLE001 - browser failure must not affect order
            self._log(f"自动打开支付页面失败，请手动打开：{exc}")

    def _prepare_payment(self, receipt: OrderReceipt) -> tuple[str, str]:
        qr_path = ""
        pay_html_path = ""
        try:
            self.store.pay_dir.mkdir(parents=True, exist_ok=True)
            qr_payload = receipt.order_code or (
                receipt.pay_url if receipt.channel == "wechat" else ""
            )
            if qr_payload:
                target = self.store.pay_dir / f"wechat_{receipt.order_id or int(time.time())}.png"
                qrcode.make(qr_payload).save(target)
                qr_path = str(target)
            if receipt.pay_html:
                target = self.store.pay_dir / f"alipay_{receipt.order_id or int(time.time())}.html"
                target.write_text(receipt.pay_html, encoding="utf-8")
                pay_html_path = str(target)
        except OSError as exc:
            self._log(f"生成本地支付文件失败，但订单已创建：{exc}")
        except Exception as exc:  # qrcode/Pillow errors
            self._log(f"生成支付二维码失败，但订单已创建：{exc}")
        return qr_path, pay_html_path

    def _verify_order(self, order_id: int) -> None:
        try:
            found = self.client.sync_order_presence(order_id)
        except CppError as exc:
            self._log(f"订单已返回，但待付款列表暂时查询失败：{exc}")
            return
        if found:
            self._log("订单已出现在「待付款」列表中")
        else:
            self._log("订单号已返回，但列表中暂未查到；可能还未刷新，请稍后手动核实")


class RunManager:
    """Thread-safe bridge between the runner and the Gradio polling loop."""

    def __init__(self, store: CredentialStore) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._state = "idle"
        self._logs: deque[str] = deque(maxlen=MAX_LOG_LINES)
        self._result: RunResult | None = None
        self._results: list[RunResult | None] = []
        self._configs: list[RunConfig] = []
        self._threads: list[threading.Thread] = []
        self._stop_event = threading.Event()
        self._coordinator = TaskCoordinator()
        self._notifier: NotifierConfig | None = None

    def log(self, message: str) -> None:
        line = f"[{now_text()}] {message}"
        with self._lock:
            self._logs.append(line)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return any(thread.is_alive() for thread in self._threads)

    def snapshot(self) -> RunnerSnapshot:
        with self._lock:
            return RunnerSnapshot(
                state=self._state,
                logs="\n".join(self._logs),
                result=self._result,
                results=list(self._results),
                configs=list(self._configs),
            )

    def start(
        self,
        config: RunConfig,
        client: CppClient,
        *,
        query_client: CppClient | None = None,
        notifier: NotifierConfig | None = None,
    ) -> None:
        self._start_tasks(
            [(config.normalized(), client, query_client)],
            config.max_tickets,
            notifier,
        )

    def start_many(
        self,
        configs: list[RunConfig],
        credentials: Credentials,
        *,
        query_credentials: Credentials | None = None,
        notifier: NotifierConfig | None = None,
        clients: list[CppClient] | None = None,
        query_clients: list[CppClient | None] | None = None,
    ) -> None:
        if not configs:
            raise RuntimeError("任务队列为空")
        normalized = [config.normalized() for config in configs]
        max_tickets = max((config.max_tickets for config in normalized), default=0)
        task_clients = clients or [CppClient(credentials) for _ in normalized]
        if len(task_clients) != len(normalized):
            raise RuntimeError("客户端数量与任务数量不一致")
        if query_clients is None:
            if query_credentials is not None and query_credentials.is_logged_in:
                task_query_clients: list[CppClient | None] = [
                    CppClient(query_credentials) for _ in normalized
                ]
            else:
                task_query_clients = [None for _ in normalized]
        else:
            task_query_clients = list(query_clients)
        if len(task_query_clients) != len(normalized):
            raise RuntimeError("查询客户端数量与任务数量不一致")
        self._start_tasks(
            [
                (config, client, query_client)
                for config, client, query_client in zip(
                    normalized,
                    task_clients,
                    task_query_clients,
                    strict=True,
                )
            ],
            max_tickets,
            notifier,
        )

    def _start_tasks(
        self,
        tasks: list[tuple[RunConfig, CppClient, CppClient | None]],
        max_tickets: int,
        notifier: NotifierConfig | None = None,
    ) -> None:
        with self._lock:
            if any(thread.is_alive() for thread in self._threads):
                raise RuntimeError("当前已有抢票任务在运行")
            self._state = "running"
            self._logs.clear()
            self._result = None
            self._results = [None] * len(tasks)
            self._configs = [config for config, _, _ in tasks]
            self._stop_event = threading.Event()
            self._coordinator = TaskCoordinator(max_tickets=max_tickets)
            self._notifier = notifier
            self._threads = []

        for index, (config, client, query_client) in enumerate(tasks):
            thread = threading.Thread(
                target=self._run_one,
                args=(index, config, client, query_client),
                name=f"cpp-ticket-runner-{index + 1}",
                daemon=True,
            )
            with self._lock:
                self._threads.append(thread)
            thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self.log("收到停止请求；若下单请求已发出，将等待该请求返回")

    def _run_one(
        self,
        index: int,
        config: RunConfig,
        client: CppClient,
        query_client: CppClient | None,
    ) -> None:
        runner = TicketRunner(
            config,
            client,
            self.store,
            log=self.log,
            stop_event=self._stop_event,
            coordinator=self._coordinator,
            query_client=query_client,
        )
        result = runner.run()
        with self._lock:
            self._results[index] = result
            if result.success:
                self._result = result
            elif self._result is None or not self._result.success:
                self._result = result
            self._refresh_state_locked()
        if result.success:
            self.log(f"流程结束：下单成功（{config.ticket_name or config.ticket_type_id}）")
            self._notify_success(config, result)
        elif result.state == "stopped":
            self.log(f"流程结束：已停止（{result.message}）")
        else:
            self.log(f"流程结束：{result.message}")

    def _notify_success(self, config: RunConfig, result: RunResult) -> None:
        notifier = self._notifier
        if notifier is None or not notifier.enabled:
            return
        title = "CPP抢票成功"
        content = (
            f"活动：{config.event_name or config.event_id}\n"
            f"票档：{config.ticket_name or config.ticket_type_id}\n"
            f"数量：{config.count}\n"
            f"订单号：{result.order_id or '未知'}\n"
            f"{result.message}"
        )
        url = result.order_detail_url

        def worker() -> None:
            for outcome in notifier.notify(title, content, url=url):
                if outcome.ok:
                    self.log(f"通知已发送：{outcome.channel}")
                else:
                    self.log(f"通知发送失败：{outcome.channel} {outcome.error}")

        threading.Thread(
            target=worker,
            name="cpp-ticket-notify",
            daemon=True,
        ).start()

    def _refresh_state_locked(self) -> None:
        if any(result is None for result in self._results):
            self._state = "running"
            return
        results = [result for result in self._results if result is not None]
        if any(result.success for result in results):
            self._state = "success"
        elif any(result.state == "blocked" for result in results):
            self._state = "blocked"
        elif any(result.state == "uncertain" for result in results):
            self._state = "uncertain"
        elif results and all(result.state == "stopped" for result in results):
            self._state = "stopped"
        elif results:
            self._state = "failed"
        else:
            self._state = "idle"


__all__ = [
    "CN_TZ",
    "RunManager",
    "RunnerSnapshot",
    "TicketRunner",
    "now_text",
    "parse_start_time",
]
