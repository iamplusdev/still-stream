# -*- coding: utf-8 -*-
"""`stillstream cookie`：PC 上读客户端库，整串输出并复制，给 NAS 控制台粘贴。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from stillstream import cli
from stillstream.cli import main

SECRET = "190894694&" + "C" * 80


def _make_db(path: Path, token: str = SECRET) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE Cookie(name Text unique,value Text,path Text,domain Text)")
    con.executemany("INSERT INTO Cookie VALUES (?,?,?,?)", [
        ("1&remember_me", "y", "/", "ximalaya.com"),
        ("1&_token", token, "/", "ximalaya.com"),
        ("unrelated", "nope", "/", "example.com"),
    ])
    con.commit()
    con.close()
    return path


def _appdata_has_client(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    return _make_db(tmp_path / "Ximalaya SetUp" / "db" / "xima.db")


def test_cookie_command_prints_header_and_copies(tmp_path, monkeypatch, capsys):
    _appdata_has_client(monkeypatch, tmp_path)
    copied: list[str] = []
    monkeypatch.setattr(cli, "_copy_to_clipboard",
                        lambda text: copied.append(text) or True)

    assert main(["cookie"]) == 0
    out = capsys.readouterr().out
    assert f"1&_token={SECRET}" in out
    assert "1&remember_me=y" in out
    assert "unrelated" not in out
    assert len(copied) == 1
    assert f"1&_token={SECRET}" in copied[0]
    assert "已复制到剪贴板" in out
    assert "NAS" in out


def test_cookie_command_no_copy_or_failed_copy_still_gives_manual_tip(
        tmp_path, monkeypatch, capsys):
    _appdata_has_client(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_copy_to_clipboard",
                        lambda text: (_ for _ in ()).throw(
                            AssertionError("--no-copy 不该碰剪贴板")))
    assert main(["cookie", "--no-copy"]) == 0
    assert SECRET in capsys.readouterr().out

    monkeypatch.setattr(cli, "_copy_to_clipboard", lambda text: False)
    assert main(["cookie"]) == 0
    out = capsys.readouterr().out
    assert SECRET in out
    assert "没能自动复制" in out and "手动选中" in out


def test_cookie_command_explicit_db(tmp_path, monkeypatch, capsys):
    db = _make_db(tmp_path / "elsewhere" / "xima.db")
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert main(["cookie", "--db", str(db), "--no-copy"]) == 0
    assert SECRET in capsys.readouterr().out


def test_cookie_command_missing_client_exits_nonzero(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert main(["cookie", "--no-copy"]) == 1
    err = capsys.readouterr().err
    assert "PC 客户端" in err
    assert "xima.db" in err


def test_copy_to_clipboard_reports_false_when_no_tool(monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    assert cli._copy_to_clipboard("x") is False
