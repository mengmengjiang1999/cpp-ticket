from __future__ import annotations

import json

import pytest

from cpp_ticket.models import Credentials
from cpp_ticket.store import (
    CredentialStore,
    build_login_export,
    dump_login_export,
    extract_login_state,
    load_login_export,
    parse_cookie_string,
)


def test_parse_cookie_header():
    cookies = parse_cookie_string("token=abc; JSESSIONID=def; acw_tc=ghi")
    assert cookies == {"token": "abc", "JSESSIONID": "def", "acw_tc": "ghi"}


def test_parse_cookie_json_array_and_object():
    raw = json.dumps(
        [
            {"name": "token", "value": "abc"},
            {"name": "JSESSIONID", "value": "def"},
            {"name": "Cookie:bad", "value": "x"},
        ]
    )
    assert parse_cookie_string(raw) == {"token": "abc", "JSESSIONID": "def"}
    assert parse_cookie_string('{"token":"abc","JSESSIONID":"def"}') == {
        "token": "abc",
        "JSESSIONID": "def",
    }


def test_parse_netscape_cookie_file():
    raw = (
        ".allcpp.cn\tTRUE\t/\tTRUE\t0\ttoken\tabc\n.allcpp.cn\tTRUE\t/\tTRUE\t0\tJSESSIONID\tdef\n"
    )
    assert parse_cookie_string(raw) == {"token": "abc", "JSESSIONID": "def"}


def test_extract_login_state_keeps_percent_encoded_value():
    cookies = extract_login_state("Cookie: token=abc%2Fdef; JSESSIONID=sid")
    assert cookies["token"] == "abc%2Fdef"
    assert cookies["JSESSIONID"] == "sid"


def test_credential_store_roundtrip(tmp_path):
    store = CredentialStore(tmp_path / "data")
    credentials = Credentials(
        token="tok",
        account="13800000000",
        cookies={"JSESSIONID": "sid"},
        nickname="测试",
        user_id=42,
        account_status=1,
        verified=True,
    )
    store.save(credentials)
    restored = store.load()
    assert restored.token == "tok"
    assert restored.cookies["JSESSIONID"] == "sid"
    assert restored.nickname == "测试"
    assert restored.user_id == 42
    mode = store.credentials_path.stat().st_mode & 0o777
    assert mode == 0o600


def test_login_export_roundtrip(tmp_path):
    credentials = Credentials(
        token="tok",
        account="13800000000",
        cookies={"JSESSIONID": "sid"},
        user_id=42,
        nickname="测试",
        account_status=1,
        verified=True,
    )
    payload = build_login_export(credentials)
    assert payload["schema"] == "cpp-ticket/login"
    path = dump_login_export(tmp_path / "login.json", payload)
    login = load_login_export(path)
    assert login["token"] == "tok"
    assert login["cookies"]["token"] == "tok"
    assert login["cookies"]["JSESSIONID"] == "sid"
    assert login["account"] == "13800000000"


def test_login_export_requires_login():
    with pytest.raises(ValueError):
        build_login_export(Credentials())


def test_load_login_export_rejects_wrong_schema(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"schema": "other"}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_login_export(path)


def test_credential_store_can_use_alternate_file(tmp_path):
    main = CredentialStore(tmp_path / "data")
    query = CredentialStore(
        tmp_path / "data",
        credentials_filename="query_credentials.json",
    )
    main.save(Credentials(token="main", cookies={"token": "main", "JSESSIONID": "a"}))
    query.save(Credentials(token="query", cookies={"token": "query", "JSESSIONID": "b"}))
    assert main.load().token == "main"
    assert query.load().token == "query"
    assert main.credentials_path != query.credentials_path
