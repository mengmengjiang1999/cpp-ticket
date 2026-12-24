from __future__ import annotations

import threading
import time

from cpp_ticket.coordinator import TaskCoordinator
from cpp_ticket.exceptions import (
    CppApiError,
    CppAuthError,
    CppChallengeError,
    CppExistingOrderError,
    CppNetworkError,
    CppSoldOutError,
)
from cpp_ticket.models import (
    Credentials,
    EventInfo,
    OrderReceipt,
    RunConfig,
    TicketData,
    TicketType,
)
from cpp_ticket.runner import RunManager, TicketRunner, parse_start_time
from cpp_ticket.store import CredentialStore


def make_ticket(**overrides) -> TicketType:
    payload = {
        "id": 6525,
        "ticketName": "DAY1 普通票",
        "ticketPrice": 10800,
        "remainderNum": 4,
        "purchaseNum": 4,
        "lockNum": 0,
        "realnameAuth": False,
        "sellStartTime": None,
        "square": "DAY1",
    }
    payload.update(overrides)
    return TicketType.from_api(payload)


class FakeClient:
    def __init__(
        self,
        tickets: list[TicketType] | None = None,
        *,
        ticket_responses: list[list[TicketType]] | None = None,
        ticket_side_effects: list[object] | None = None,
        purchase_side_effects: list[object] | None = None,
        unpaid_orders: list[dict] | None = None,
        receipt: OrderReceipt | None = None,
    ) -> None:
        self.credentials = Credentials(
            token="tok",
            cookies={"token": "tok", "JSESSIONID": "sid"},
            user_id=42,
            account_status=1,
            verified=True,
        )
        self.tickets = tickets or [make_ticket()]
        self.ticket_responses = list(ticket_responses or [])
        self.ticket_side_effects = list(ticket_side_effects or [])
        self.purchase_side_effects = list(purchase_side_effects or [])
        self.unpaid_orders = list(unpaid_orders or [])
        self.pay_again_receipt: OrderReceipt | None = None
        self.pay_again_calls: list[dict] = []
        self.ticket_calls = 0
        self.receipt = receipt or OrderReceipt(
            channel="wechat", order_id=1001, order_code="weixin://pay/test"
        )
        self.attempts = 0

    def sync_user(self):
        return self.credentials

    def now(self) -> float:
        return time.time()

    def get_ticket_data(self, event_id: int) -> TicketData:
        self.ticket_calls += 1
        if self.ticket_side_effects:
            effect = self.ticket_side_effects.pop(0)
            if isinstance(effect, BaseException):
                raise effect
            tickets = effect
        elif self.ticket_responses:
            tickets = self.ticket_responses.pop(0)
        else:
            tickets = self.tickets
        return TicketData(
            event=EventInfo(id=event_id, name="COMICUP 33"),
            tickets=tickets,
            ticket_main={"eventName": "COMICUP 33"},
        )

    def purchase(self, ticket, **kwargs):
        self.attempts += 1
        if self.purchase_side_effects:
            effect = self.purchase_side_effects.pop(0)
            if isinstance(effect, BaseException):
                raise effect
            return effect
        return self.receipt

    def sync_order_presence(self, order_id: int):
        return {"id": order_id}

    def get_unpaid_orders(self, *, size: int = 30):
        return self.unpaid_orders

    def pay_again(self, order_id: int, **kwargs):
        self.pay_again_calls.append({"order_id": order_id, **kwargs})
        if self.pay_again_receipt is not None:
            return self.pay_again_receipt
        return OrderReceipt(channel=kwargs.get("channel", "wechat"), order_id=order_id)


def run_config(**overrides) -> RunConfig:
    payload = {
        "event_id": 7454,
        "ticket_type_id": 6525,
        "count": 1,
        "purchaser_ids": [],
        "interval_ms": 250,
        "duration_minutes": 1,
        "payment_channel": "wechat",
        "submit_at_start": True,
        "square": "DAY1",
        "fast_phase_minutes": 3.0,
        "camping_interval_ms": 500,
        "auto_switch_to_camping": True,
        "jitter_ratio": 0.0,
    }
    payload.update(overrides)
    return RunConfig(**payload)


def run_ticket(
    client: FakeClient,
    config: RunConfig,
    tmp_path,
    logs=None,
    coordinator=None,
    query_client=None,
):
    logs = logs if logs is not None else []
    runner = TicketRunner(
        config,
        client,
        CredentialStore(tmp_path),
        log=logs.append,
        stop_event=threading.Event(),
        coordinator=coordinator,
        query_client=query_client,
    )
    return runner.run(), logs


def test_immediate_success_generates_qr(tmp_path):
    client = FakeClient()
    result, logs = run_ticket(client, run_config(), tmp_path)
    assert result.success is True
    assert result.state == "success"
    assert result.attempts == 1
    assert client.attempts == 1
    assert result.order_id == 1001
    assert result.qr_path
    assert (tmp_path / "pay").is_dir()
    assert any("下单成功" in line for line in logs)


def test_alipay_success_writes_html(tmp_path):
    receipt = OrderReceipt(
        channel="alipay",
        order_id=1002,
        pay_html="<form action='https://alipay.example/pay'></form>",
    )
    client = FakeClient(receipt=receipt)
    result, _ = run_ticket(client, run_config(payment_channel="alipay"), tmp_path)
    assert result.success is True
    assert result.pay_html_path
    assert "<form" in (tmp_path / "pay" / "alipay_1002.html").read_text(encoding="utf-8")


def test_sold_out_then_success_retries(tmp_path):
    client = FakeClient(
        purchase_side_effects=[
            CppSoldOutError("库存不足"),
            OrderReceipt(channel="wechat", order_id=1003, order_code="weixin://pay"),
        ]
    )
    result, _ = run_ticket(client, run_config(), tmp_path)
    assert result.success is True
    assert result.attempts == 2
    assert client.attempts == 2


def test_generic_api_error_retries(tmp_path):
    client = FakeClient(
        purchase_side_effects=[
            CppApiError("系统繁忙，请稍后再试"),
            OrderReceipt(channel="wechat", order_id=1004, order_code="weixin://pay"),
        ]
    )
    result, _ = run_ticket(client, run_config(), tmp_path)
    assert result.success is True
    assert result.attempts == 2


def test_channel_not_supported_at_open_is_retried(tmp_path):
    client = FakeClient(
        purchase_side_effects=[
            CppApiError("当前渠道暂不支持下单"),
            OrderReceipt(channel="wechat", order_id=1006, order_code="weixin://pay"),
        ]
    )
    result, _ = run_ticket(client, run_config(), tmp_path)
    assert result.success is True
    assert result.attempts == 2
    assert client.attempts == 2


def test_challenge_stops(tmp_path):
    client = FakeClient(purchase_side_effects=[CppChallengeError("请完成人机校验")])
    result, _ = run_ticket(client, run_config(), tmp_path)
    assert result.success is False
    assert result.state == "blocked"
    assert result.attempts == 1
    assert client.attempts == 1
    assert "不会绕过" in result.message


def test_account_that_needs_quiz_stops(tmp_path):
    client = FakeClient()
    client.credentials.account_status = 2
    result, _ = run_ticket(client, run_config(), tmp_path)
    assert result.success is False
    assert result.state == "blocked"
    assert result.attempts == 0
    assert "答题" in result.message


def test_uncertain_network_error_stops_without_retry(tmp_path):
    client = FakeClient(purchase_side_effects=[CppNetworkError("读取超时", uncertain=True)])
    result, _ = run_ticket(client, run_config(), tmp_path)
    assert result.success is False
    assert result.state == "uncertain"
    assert result.uncertain is True
    assert result.attempts == 1
    assert client.attempts == 1
    assert "待付款" in result.message


def test_connect_timeout_is_retried(tmp_path):
    client = FakeClient(
        purchase_side_effects=[
            CppNetworkError("连接超时（请求未发出）", uncertain=False),
            OrderReceipt(channel="wechat", order_id=1005, order_code="weixin://pay"),
        ]
    )
    result, _ = run_ticket(client, run_config(), tmp_path)
    assert result.success is True
    assert result.attempts == 2


def test_realname_ticket_requires_matching_purchasers(tmp_path):
    client = FakeClient(tickets=[make_ticket(realnameAuth=True)])
    result, _ = run_ticket(client, run_config(), tmp_path)
    assert result.success is False
    assert result.state == "failed"
    assert result.attempts == 0
    assert "购票人" in result.message


def test_restock_mode_polls_until_ticket_available(tmp_path):
    client = FakeClient(
        ticket_responses=[
            [make_ticket(remainderNum=0)],
            [make_ticket(remainderNum=1)],
        ]
    )
    result, _ = run_ticket(
        client,
        run_config(submit_at_start=False),
        tmp_path,
    )
    assert result.success is True
    assert result.attempts == 1
    assert client.attempts == 1


def test_restock_poll_transient_error_does_not_abort(tmp_path):
    client = FakeClient(
        ticket_side_effects=[
            [make_ticket(remainderNum=0)],
            CppNetworkError("网络连接中断", uncertain=False),
            [make_ticket(remainderNum=1)],
        ]
    )
    result, logs = run_ticket(
        client,
        run_config(submit_at_start=False, camping_interval_ms=500),
        tmp_path,
    )
    assert result.success is True
    assert result.attempts == 1
    assert any("蹲余票查询失败" in line for line in logs)


def test_fast_phase_auto_switches_to_camping(tmp_path):
    client = FakeClient()
    result, logs = run_ticket(
        client,
        run_config(fast_phase_minutes=0.0, camping_interval_ms=500),
        tmp_path,
    )
    assert result.success is True
    assert any("转入蹲余票" in line for line in logs)


def test_existing_unpaid_order_is_recovered(tmp_path):
    client = FakeClient(
        purchase_side_effects=[CppExistingOrderError("有尚未完成订单")],
        unpaid_orders=[
            {
                "id": 777,
                "eventName": "COMICUP 33",
                "ticketName": "DAY1 普通票",
                "square": "DAY1",
                "ticketCount": 1,
            }
        ],
    )
    result, _ = run_ticket(client, run_config(), tmp_path)
    assert result.success is True
    assert result.order is not None
    assert result.order_id == 777
    assert "未付款" in result.message


def test_success_without_payment_uses_pay_again(tmp_path):
    client = FakeClient(
        receipt=OrderReceipt(channel="wechat", order_id=2000),
    )
    client.pay_again_receipt = OrderReceipt(
        channel="wechat",
        order_id=2000,
        pay_url="https://pay.example/wechat",
    )
    result, _ = run_ticket(client, run_config(), tmp_path)
    assert result.success is True
    assert result.pay_url == "https://pay.example/wechat"
    assert result.qr_path
    assert client.pay_again_calls


def test_group_already_won_stops_task(tmp_path):
    coordinator = TaskCoordinator(max_tickets=0)
    coordinator.record_win("7454:DAY1", order_id=1, count=1)
    client = FakeClient()
    result, _ = run_ticket(
        client,
        run_config(),
        tmp_path,
        coordinator=coordinator,
    )
    assert result.success is False
    assert result.state == "stopped"
    assert "同场次" in result.message
    assert client.attempts == 0


def test_parse_start_time_rejects_bad_format():
    assert parse_start_time("2026-12-23 18:00:00") == 1798020000000
    try:
        parse_start_time("tomorrow")
    except ValueError as exc:
        assert "开售时间" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def test_run_manager_reports_success(tmp_path):
    manager = RunManager(CredentialStore(tmp_path))
    manager.start(run_config(), FakeClient())
    deadline = time.monotonic() + 3
    while manager.is_running and time.monotonic() < deadline:
        time.sleep(0.02)
    snapshot = manager.snapshot()
    assert snapshot.state == "success"
    assert snapshot.result is not None and snapshot.result.success is True
    assert "流程结束" in snapshot.logs


def test_coordinator_conflict_and_max_tickets():
    coordinator = TaskCoordinator(max_tickets=1)
    assert coordinator.stop_reason("7454:DAY1") == ""
    coordinator.record_win("7454:DAY1", order_id=1, count=1)
    assert "同场次" in coordinator.stop_reason("7454:DAY1")
    assert "总票数" in coordinator.stop_reason("7454:DAY2")


def test_manager_start_many_runs_parallel_tasks(tmp_path):
    manager = RunManager(CredentialStore(tmp_path))
    configs = [
        run_config(),
        run_config(
            ticket_type_id=6526,
            square="DAY2",
            ticket_name="DAY2 普通票",
        ),
    ]
    clients = [
        FakeClient(),
        FakeClient(
            tickets=[
                make_ticket(
                    id=6526,
                    ticketName="DAY2 普通票",
                    square="DAY2",
                )
            ]
        ),
    ]
    manager.start_many(
        configs,
        Credentials(token="t", cookies={"token": "t", "JSESSIONID": "s"}),
        clients=clients,
    )
    deadline = time.monotonic() + 3
    while manager.is_running and time.monotonic() < deadline:
        time.sleep(0.02)
    snapshot = manager.snapshot()
    assert snapshot.state == "success"
    assert len(snapshot.results) == 2
    assert all(result is not None and result.success for result in snapshot.results)
    assert len(snapshot.configs) == 2


def test_manager_sends_success_notification(tmp_path):
    class FakeNotifier:
        enabled = True

        def __init__(self):
            self.event = threading.Event()
            self.calls = []

        def notify(self, title, content, **kwargs):
            self.calls.append((title, content, kwargs))
            self.event.set()
            return []

    notifier = FakeNotifier()
    manager = RunManager(CredentialStore(tmp_path))
    manager.start(run_config(), FakeClient(), notifier=notifier)
    assert notifier.event.wait(2.0)
    assert notifier.calls
    assert "下单成功" in notifier.calls[0][1]


def test_auto_open_payment_opens_url(tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr("cpp_ticket.runner.webbrowser.open", lambda url: opened.append(url))
    client = FakeClient(
        receipt=OrderReceipt(
            channel="wechat",
            order_id=3000,
            pay_url="https://pay.example/auto",
        )
    )
    result, _ = run_ticket(
        client,
        run_config(auto_open_payment=True),
        tmp_path,
    )
    assert result.success is True
    assert opened == ["https://pay.example/auto"]


def test_query_client_handles_restock_polling(tmp_path):
    purchase = FakeClient(tickets=[make_ticket(remainderNum=0)])
    query = FakeClient(tickets=[make_ticket(remainderNum=1)])
    result, logs = run_ticket(
        purchase,
        run_config(submit_at_start=False),
        tmp_path,
        query_client=query,
    )
    assert result.success is True
    assert purchase.ticket_calls == 1
    assert purchase.attempts == 1
    assert query.ticket_calls >= 1
    assert query.attempts == 0
    assert any("余票查询账号" in line for line in logs)


def test_query_account_auth_error_is_reported(tmp_path):
    purchase = FakeClient(tickets=[make_ticket(remainderNum=0)])
    query = FakeClient(ticket_side_effects=[CppAuthError("登录态已失效，请重新登录")])
    result, _ = run_ticket(
        purchase,
        run_config(submit_at_start=False),
        tmp_path,
        query_client=query,
    )
    assert result.success is False
    assert result.state == "failed"
    assert "余票查询账号登录已失效" in result.message


def test_manager_start_uses_query_client(tmp_path):
    manager = RunManager(CredentialStore(tmp_path))
    purchase = FakeClient(tickets=[make_ticket(remainderNum=0)])
    query = FakeClient(tickets=[make_ticket(remainderNum=1)])
    manager.start(
        run_config(submit_at_start=False),
        purchase,
        query_client=query,
    )
    deadline = time.monotonic() + 3
    while manager.is_running and time.monotonic() < deadline:
        time.sleep(0.02)
    snapshot = manager.snapshot()
    assert snapshot.state == "success"
    assert query.ticket_calls >= 1


def test_manager_start_many_accepts_query_clients(tmp_path):
    manager = RunManager(CredentialStore(tmp_path))
    purchase = FakeClient(tickets=[make_ticket(remainderNum=0)])
    query = FakeClient(tickets=[make_ticket(remainderNum=1)])
    manager.start_many(
        [run_config(submit_at_start=False)],
        Credentials(token="t", cookies={"token": "t", "JSESSIONID": "s"}),
        clients=[purchase],
        query_clients=[query],
    )
    deadline = time.monotonic() + 3
    while manager.is_running and time.monotonic() < deadline:
        time.sleep(0.02)
    snapshot = manager.snapshot()
    assert snapshot.state == "success"
    assert query.ticket_calls >= 1
