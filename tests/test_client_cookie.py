# -*- coding: utf-8 -*-
"""从 PC 客户端本地库读 Cookie：不再依赖抓包软件。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from stillstream.adapters.client_cookie import (ClientCookieError,
                                                cookie_from_db,
                                                find_client_db)

SECRET = "190894694&" + "A" * 90


def _make_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE Cookie(name Text unique,value Text,path Text,domain Text)")
    con.executemany("INSERT INTO Cookie VALUES (?,?,?,?)", [
        ("1&remember_me", "y", "/", "ximalaya.com"),
        ("1&_token", SECRET, "/", "ximalaya.com"),
        ("1_l_flag", "190894694&abc", "/", "ximalaya.com"),
        ("unrelated", "nope", "/", "example.com"),
    ])
    con.commit()
    con.close()


def test_find_client_db_under_appdata(tmp_path, monkeypatch):
    db = tmp_path / "Ximalaya SetUp" / "db" / "xima.db"
    _make_db(db)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert find_client_db() == db


def test_cookie_from_db_builds_header_for_ximalaya_only(tmp_path):
    db = tmp_path / "xima.db"
    _make_db(db)
    cookie = cookie_from_db(db)
    assert f"1&_token={SECRET}" in cookie
    assert "1&remember_me=y" in cookie
    assert "1_l_flag=190894694&abc" in cookie
    assert "unrelated" not in cookie
    assert "; " in cookie


def test_cookie_from_db_reads_fresh_wal_rows(tmp_path):
    """客户端开着时新登录的票据可能还在 -wal 里：拷贝副本要能读到。"""
    db = tmp_path / "xima.db"
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE Cookie(name Text unique,value Text,path Text,domain Text)")
    con.commit()
    con.execute("INSERT INTO Cookie VALUES ('1&_token', ?, '/', 'ximalaya.com')",
                ("wal-token-123",))
    con.commit()
    try:
        assert "1&_token=wal-token-123" in cookie_from_db(db)
    finally:
        con.close()


def test_cookie_from_db_requires_login_token(tmp_path):
    db = tmp_path / "xima.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE Cookie(name Text unique,value Text,path Text,domain Text)")
    con.execute("INSERT INTO Cookie VALUES ('theme', 'dark', '/', 'ximalaya.com')")
    con.commit()
    con.close()
    with pytest.raises(ClientCookieError, match="1&_token"):
        cookie_from_db(db)


def test_cookie_from_db_missing_file(tmp_path):
    with pytest.raises(ClientCookieError, match="找不到"):
        cookie_from_db(tmp_path / "nope.db")
