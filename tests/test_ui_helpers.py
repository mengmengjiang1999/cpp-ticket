from __future__ import annotations

from cpp_ticket.models import OrderReceipt, RunResult, TicketType


def test_ui_module_imports_and_renders_idle_status():
    from app_cmd import ticker

    assert "尚未开始" in ticker._status_html("idle", None)
    assert "下单成功" in ticker._status_html(
        "success", RunResult(success=True, state="success", message="ok")
    )
    assert "不会自动破解" in ticker._result_html(
        RunResult(success=False, state="blocked", message="请完成人机校验")
    )


def test_ui_result_contains_order_and_qr_hint():
    from app_cmd import ticker

    result = RunResult(
        success=True,
        state="success",
        message="下单成功",
        order=OrderReceipt(channel="wechat", order_id=123, order_code="weixin://x"),
    )
    html = ticker._result_html(result)
    assert "123" in html
    assert "微信" in html
    assert "我的票单" in html


def test_ticket_note_contains_realname_hint():
    from app_cmd import ticker

    ticket = TicketType.from_api(
        {
            "id": 1,
            "ticketName": "DAY1 普通票",
            "ticketPrice": 10800,
            "remainderNum": 4,
            "purchaseNum": 4,
            "realnameAuth": True,
        }
    )
    note = ticker._ticket_note(ticker._ticket_state(ticket))
    assert "DAY1 普通票" in note
    assert "需要实名购票人" in note
    assert "18.00" in note or "108.00" in note


def test_export_config_callback_writes_json(tmp_path, monkeypatch):
    from app_cmd import ticker
    from cpp_ticket.store import CredentialStore

    monkeypatch.setattr(ticker, "STORE", CredentialStore(tmp_path))
    state = {
        "6525": {
            "id": 6525,
            "name": "DAY1 普通票",
            "square": "DAY1",
            "price": 10800,
            "realname_auth": True,
        },
        "__event__": {
            "id": 7454,
            "name": "COMICUP 33",
            "date": "2026-12-26 ~ 2026-12-27",
            "place": "上海 · 青浦 · 国家会展中心",
        },
    }
    update, feedback = ticker._export_config(
        "7454",
        "6525",
        1,
        ["11"],
        "2026-12-23 18:00:00",
        800,
        20,
        "wechat",
        True,
        3.0,
        500,
        True,
        0,
        False,
        state,
    )
    assert "已导出" in feedback
    assert "不包含 Cookie/token" in feedback
    files = list((tmp_path / "exports").glob("cpp-config-7454-6525-*.json"))
    assert len(files) == 1
    assert update["value"] == str(files[0])


def _fake_loaded_event(ticket_value="6525", quantity=1, purchasers=None):
    import gradio as gr

    return (
        gr.update(value="<div>event</div>"),
        gr.update(choices=[("DAY1 普通票", "6525")], value=ticket_value),
        gr.update(value=quantity, maximum=4),
        "2026-12-23 18:00:00",
        gr.update(choices=[("张三", "11")], value=purchasers or []),
        gr.update(value="<div>ticket note</div>"),
        gr.update(value={"6525": {"id": 6525}}),
        "已读取 1 位购票人",
        "✅ 已加载",
    )


def test_import_config_fills_all_fields(tmp_path, monkeypatch):
    from app_cmd import ticker
    from cpp_ticket.portable import build_config, dump_config

    payload = build_config(
        event={"id": 7454, "name": "COMICUP 33"},
        ticket={"id": 6525, "name": "DAY1 普通票", "price": 10800, "realname_auth": True},
        quantity=1,
        purchaser_ids=[11],
        run={
            "start_time": "2026-12-23 18:00:00",
            "interval_ms": 900,
            "duration_minutes": 30,
            "payment_channel": "alipay",
            "submit_at_start": False,
        },
    )
    path = dump_config(tmp_path / "config.json", payload)
    monkeypatch.setattr(ticker, "_load_event", lambda *args: _fake_loaded_event(purchasers=["11"]))
    result = ticker._import_config(str(path))
    assert len(result) == 21
    assert result[0].endswith("event=7454")
    assert result[4] == "2026-12-23 18:00:00"
    assert result[10]["value"] == 900
    assert result[11]["value"] == 30
    assert result[12]["value"] == "alipay"
    assert result[13]["value"] is False
    assert result[14]["value"] == 3.0
    assert result[15]["value"] == 1000
    assert result[16]["value"] is True
    assert result[17]["value"] == 0
    assert result[18]["value"] is False
    assert "已导入" in result[19]
    assert "导入不会自动开始" in result[20]


def test_import_config_reports_missing_ticket_and_purchaser(tmp_path, monkeypatch):
    from app_cmd import ticker
    from cpp_ticket.portable import build_config, dump_config

    payload = build_config(
        event={"id": 7454, "name": "COMICUP 33"},
        ticket={"id": 9999, "name": "不存在的票档", "price": 10800, "realname_auth": True},
        quantity=4,
        purchaser_ids=[11],
        run={},
    )
    path = dump_config(tmp_path / "config.json", payload)
    monkeypatch.setattr(
        ticker,
        "_load_event",
        lambda *args: _fake_loaded_event(ticket_value="6525", quantity=2, purchasers=[]),
    )
    result = ticker._import_config(str(path))
    assert "票档" in result[19]
    assert "购票人" in result[19]
    assert "数量" in result[19]


def test_import_config_rejects_bad_json(tmp_path):
    from app_cmd import ticker

    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    result = ticker._import_config(str(path))
    assert len(result) == 21
    assert result[19].startswith("❌ 导入失败")


def test_open_pay_page_without_any_result_returns_inline_hint(monkeypatch):
    from app_cmd import ticker
    from cpp_ticket.runner import RunManager
    from cpp_ticket.store import CredentialStore

    monkeypatch.setattr(ticker, "RUNNER", RunManager(CredentialStore()))
    message = ticker._open_pay_page()
    assert "当前没有可打开的支付页面" in message
    assert "本轮成功下单后" in message


def test_clear_payment_ui_hides_previous_payment_artifacts():
    from app_cmd import ticker

    qr, pay, order, result, feedback = ticker._clear_payment_ui()
    assert qr["visible"] is False
    assert pay["visible"] is False
    assert order["visible"] is False
    assert result == ""
    assert feedback == ""


def test_add_queue_and_clear_queue(tmp_path, monkeypatch):
    from app_cmd import ticker
    from cpp_ticket.store import CredentialStore

    store = CredentialStore(tmp_path)
    monkeypatch.setattr(ticker, "STORE", store)
    state = {
        "6525": {
            "id": 6525,
            "name": "DAY1 普通票",
            "square": "DAY1",
            "price": 10800,
            "realname_auth": True,
        },
        "__event__": {
            "id": 7454,
            "name": "COMICUP 33",
            "date": "2026-12-26 ~ 2026-12-27",
            "place": "上海 · 青浦 · 国家会展中心",
        },
    }
    queue, summary, feedback = ticker._add_to_queue(
        "7454",
        "6525",
        1,
        ["11"],
        "2026-12-23 18:00:00",
        800,
        20,
        "wechat",
        True,
        3.0,
        1000,
        True,
        1,
        False,
        state,
        [],
    )
    assert len(queue) == 1
    assert "COMICUP 33" in summary
    assert "已加入队列" in feedback
    assert store.load_settings()["queue"][0]["event_id"] == 7454

    same, _, duplicate_feedback = ticker._add_to_queue(
        "7454",
        "6525",
        1,
        ["11"],
        "2026-12-23 18:00:00",
        800,
        20,
        "wechat",
        True,
        3.0,
        1000,
        True,
        1,
        False,
        state,
        queue,
    )
    assert len(same) == 1
    assert "已经" in duplicate_feedback

    empty, empty_summary, cleared = ticker._clear_queue(queue)
    assert empty == []
    assert "队列为空" in empty_summary
    assert "清空" in cleared


def test_start_empty_queue_returns_error(monkeypatch):
    from app_cmd import ticker
    from cpp_ticket.models import Credentials
    from cpp_ticket.runner import RunManager
    from cpp_ticket.store import CredentialStore

    monkeypatch.setattr(ticker, "STORE", CredentialStore())
    monkeypatch.setattr(ticker, "RUNNER", RunManager(CredentialStore()))
    monkeypatch.setattr(
        ticker,
        "_load_credentials",
        lambda: Credentials(token="t", cookies={"token": "t", "JSESSIONID": "s"}),
    )
    message = ticker._start_queue([], 0, "", "", "", "", "", "")
    assert "队列为空" in message


def test_start_queue_overrides_cap_and_passes_notifier(tmp_path, monkeypatch):
    from app_cmd import ticker
    from cpp_ticket.models import Credentials
    from cpp_ticket.portable import build_config
    from cpp_ticket.store import CredentialStore

    monkeypatch.setattr(ticker, "STORE", CredentialStore(tmp_path))
    query_store = CredentialStore(
        tmp_path,
        credentials_filename="query_credentials.json",
    )
    query_store.save(Credentials(token="q", cookies={"token": "q", "JSESSIONID": "q"}))
    monkeypatch.setattr(ticker, "QUERY_STORE", query_store)
    monkeypatch.setattr(
        ticker,
        "_load_credentials",
        lambda: Credentials(token="t", cookies={"token": "t", "JSESSIONID": "s"}),
    )

    class FakeRunner:
        is_running = False

        def __init__(self):
            self.configs = []
            self.notifier = None

        def start_many(
            self,
            configs,
            credentials,
            *,
            query_credentials=None,
            notifier=None,
        ):
            self.configs = configs
            self.credentials = credentials
            self.query_credentials = query_credentials
            self.notifier = notifier

    runner = FakeRunner()
    monkeypatch.setattr(ticker, "RUNNER", runner)
    payload = build_config(
        event={"id": 7454, "name": "COMICUP 33"},
        ticket={"id": 6525, "name": "DAY1 普通票", "price": 10800, "realname_auth": True},
        quantity=1,
        purchaser_ids=[11],
        run={"max_tickets": 0, "fast_phase_minutes": 3.0},
    )
    message = ticker._start_queue(
        [payload],
        2,
        "sct",
        "",
        "",
        "",
        "",
        "https://example.com/hook",
    )
    assert "已启动" in message
    assert len(runner.configs) == 1
    assert runner.configs[0].max_tickets == 2
    assert runner.query_credentials is not None
    assert runner.query_credentials.token == "q"
    assert runner.notifier.enabled is True
    assert runner.notifier.serverchan_key == "sct"
    assert runner.notifier.webhook_url == "https://example.com/hook"


def test_on_start_passes_phase_and_notifier(tmp_path, monkeypatch):
    from app_cmd import ticker
    from cpp_ticket.models import Credentials
    from cpp_ticket.store import CredentialStore

    monkeypatch.setattr(ticker, "STORE", CredentialStore(tmp_path))
    query_store = CredentialStore(
        tmp_path,
        credentials_filename="query_credentials.json",
    )
    query_store.save(Credentials(token="q", cookies={"token": "q", "JSESSIONID": "q"}))
    monkeypatch.setattr(ticker, "QUERY_STORE", query_store)
    monkeypatch.setattr(
        ticker,
        "_load_credentials",
        lambda: Credentials(token="t", cookies={"token": "t", "JSESSIONID": "s"}),
    )
    monkeypatch.setattr(ticker, "_client_from_store", lambda: object())

    class FakeRunner:
        is_running = False

        def start(self, config, client, *, query_client=None, notifier=None):
            self.config = config
            self.client = client
            self.query_client = query_client
            self.notifier = notifier

    runner = FakeRunner()
    monkeypatch.setattr(ticker, "RUNNER", runner)
    state = {
        "6525": {
            "id": 6525,
            "name": "DAY1 普通票",
            "square": "DAY1",
            "price": 10800,
            "realname_auth": True,
        },
        "__event__": {"id": 7454, "name": "COMICUP 33"},
    }
    message = ticker._on_start(
        "7454",
        "6525",
        1,
        ["11"],
        "2026-12-23 18:00:00",
        800,
        20,
        "wechat",
        True,
        2.5,
        1200,
        False,
        1,
        True,
        "sct",
        "",
        "",
        "",
        "",
        "https://example.com/hook",
        state,
    )
    assert "已启动" in message
    assert runner.config.square == "DAY1"
    assert runner.config.fast_phase_minutes == 2.5
    assert runner.config.camping_interval_ms == 1200
    assert runner.config.auto_switch_to_camping is False
    assert runner.config.max_tickets == 1
    assert runner.config.auto_open_payment is True
    assert runner.query_client is not None
    assert runner.query_client.credentials.token == "q"
    assert runner.notifier.enabled is True
    assert runner.notifier.serverchan_key == "sct"


def test_task_panel_lists_multiple_tasks():
    from app_cmd import ticker
    from cpp_ticket.models import RunConfig, RunResult
    from cpp_ticket.runner import RunnerSnapshot

    config = RunConfig(
        event_id=7454,
        ticket_type_id=6525,
        event_name="COMICUP 33",
        ticket_name="DAY1 普通票",
        square="DAY1",
    )
    snapshot = RunnerSnapshot(
        state="running",
        logs="",
        result=None,
        results=[RunResult(success=False, state="stopped", message="同场次其他任务已成功")],
        configs=[config],
    )
    html = ticker._task_panel_html(snapshot)
    assert "COMICUP 33" in html
    assert "DAY1 普通票" in html
    assert "已停止" in html


def test_query_account_html_fallback_and_same_account_warning(tmp_path, monkeypatch):
    from app_cmd import ticker
    from cpp_ticket.models import Credentials
    from cpp_ticket.store import CredentialStore

    main_store = CredentialStore(tmp_path)
    query_store = CredentialStore(
        tmp_path,
        credentials_filename="query_credentials.json",
    )
    monkeypatch.setattr(ticker, "STORE", main_store)
    monkeypatch.setattr(ticker, "QUERY_STORE", query_store)
    assert "未配置独立的余票查询账号" in ticker._query_account_html()
    credentials = Credentials(
        token="q",
        cookies={"token": "q", "JSESSIONID": "x"},
        account="13800000000",
        nickname="查询号",
    )
    main_store.save(credentials)
    query_store.save(credentials)
    html = ticker._query_account_html()
    assert "查询号" in html
    assert "相同" in html


def test_query_import_cookie_saves_to_query_store(tmp_path, monkeypatch):
    from app_cmd import ticker
    from cpp_ticket.models import Credentials
    from cpp_ticket.store import CredentialStore

    query_store = CredentialStore(
        tmp_path,
        credentials_filename="query_credentials.json",
    )
    monkeypatch.setattr(ticker, "QUERY_STORE", query_store)
    monkeypatch.setattr(
        ticker.CppClient,
        "verify_cookies",
        lambda self, cookies: Credentials(
            token="q",
            cookies={"token": "q", "JSESSIONID": "x"},
            account="13800000000",
            nickname="查询号",
        ),
    )
    html, feedback, field = ticker._query_import_cookie("token=q; JSESSIONID=x")
    assert "查询号" in html
    assert "校验通过" in feedback
    assert field["value"] == ""
    assert query_store.load().token == "q"
