# -*- coding: utf-8 -*-
"""Webhook 推送：模板渲染 + 真的打一次本地 HTTP 服务。

不 mock urllib——推送是旁路，但「能不能发出去」正是它唯一的价值，
用真 socket 验一次才放心。
"""
from __future__ import annotations

import json

import pytest

from stillstream.config import Config, load_config, patch_config
from stillstream.notify import (DEFAULT_BODY, Notifier, NotifyError,
                                render_body, validate)

from conftest import HttpSink


def _ctx(**kw):
    from stillstream.notify import _context
    return _context(kw.pop("event", "album_done"), kw.pop("t", "标题"),
                    kw.pop("log", "正文"), **kw)


# ---------- 模板渲染 ----------
def test_render_keeps_shape_and_fills_placeholders():
    tpl = ('{"title": "{t}", "content": "{log}", "level": "{level}",'
           ' "album": "{album}", "n": "{done}/{total}", "keep": "{nope}"}')
    payload, ctype = render_body(tpl, _ctx(album="三体", done=1, total=9))
    assert ctype.startswith("application/json")
    body = json.loads(payload)
    assert body["title"] == "标题"
    assert body["content"] == "正文"
    assert body["level"] == "info"          # 事件自带的默认级别
    assert body["album"] == "三体"
    assert body["n"] == "1/9"
    assert body["keep"] == "{nope}"         # 不认识的占位符原样留着


def test_render_escapes_quotes_and_newlines():
    """正文里有引号/换行也必须拼出合法 JSON——这类消息最容易把模板撑坏。"""
    payload, _ = render_body(DEFAULT_BODY, _ctx(log='他说"下完了"\n第二行'))
    body = json.loads(payload)              # 解析不过就会在这里炸
    assert '他说"下完了"' in body["content"]
    assert "\n" in body["content"]


def test_render_plain_text_template():
    payload, ctype = render_body("下完了：{t}", _ctx())
    assert ctype.startswith("text/plain")
    assert payload.decode() == "下完了：标题"


def test_render_rejects_broken_json():
    with pytest.raises(NotifyError):
        render_body('{"title": "{t}",}', _ctx())
    with pytest.raises(NotifyError):
        validate("[")


def test_missing_fields_do_not_leak_placeholders():
    """没有的字段给空串，别让用户收到「还剩 {left} 集」。"""
    payload, _ = render_body('{"c": "剩 {left} 集"}', _ctx())
    assert "{" not in json.loads(payload)["c"]


# ---------- 发送 ----------
def test_send_posts_json_to_endpoint(sink):
    n = Notifier(sink.url, DEFAULT_BODY, timeout=5, events={"album_done"})
    ok, detail = n.send("album_done", "《三体》下载完成", "全部 2632 集已入库。",
                        album="三体", done=2632, total=2632)
    assert ok, detail
    assert len(sink.requests) == 1
    req = sink.requests[0]
    assert req["path"] == "/message"
    assert req["ctype"].startswith("application/json")
    assert req["ua"].startswith("stillstream/")
    body = json.loads(req["body"])
    assert body["title"] == "《三体》下载完成"
    assert "2632" in body["content"]


def test_send_reports_http_error(sink):
    sink.status = 500
    n = Notifier(sink.url, DEFAULT_BODY, timeout=5, events={"album_done"})
    ok, detail = n.send("album_done", "标题", "正文")
    assert ok is False
    assert "500" in detail


def test_send_unreachable_is_not_fatal():
    # 关掉的端口：立刻 ECONNREFUSED，不该抛异常出去
    s = HttpSink()
    url = s.url
    s.close()
    n = Notifier(url, DEFAULT_BODY, timeout=2, events={"album_done"})
    ok, detail = n.send("album_done", "标题", "正文")
    assert ok is False
    assert "连不上" in detail


def test_emit_skips_unsubscribed_and_never_raises(sink):
    n = Notifier(sink.url, DEFAULT_BODY, timeout=5, events={"album_done"})
    n.emit("risk", "命中风控", "冷却 60 分钟")     # 没订阅，不发送
    assert sink.requests == []
    n.emit("album_done", "标题", "正文")
    assert len(sink.requests) == 1

    # 推送地址写坏了也只记日志，不往外抛
    bad = Notifier("http://127.0.0.1:1/x", DEFAULT_BODY, timeout=1,
                   events={"risk"})
    bad.emit("risk", "标题", "正文")


def test_emit_logs_why_a_real_event_was_skipped():
    """测试推送不经过 emit；真实事件被跳过时，日志必须说清原因。"""
    logs: list[str] = []
    n = Notifier("http://127.0.0.1:9/x", DEFAULT_BODY,
                 events=set(), log=logs.append)
    n.emit("album_done", "《三体》下载完成", "全部 2632 集已入库。")
    assert any("跳过 album_done" in line and "未订阅" in line for line in logs)
    # album_archived 是内部事件，不属于用户可订阅的推送时机，不该刷日志
    n.emit("album_archived", "《三体》已入库", "2632 集")
    assert len(logs) == 1


def test_notifier_is_callable_for_runner(sink):
    """runner._emit 用 `notify(event, title, content, **fields)` 调用。

    Notifier 没有 __call__ 时真实事件全部 TypeError 并被 _emit 静默吞掉，
    只有 `.test()` 能发——这里把那条链路钉住。
    """
    logs: list[str] = []
    n = Notifier(sink.url, DEFAULT_BODY, timeout=5,
                 events={"album_done"}, log=logs.append)
    assert callable(n)
    n("album_done", "《三体》下载完成", "全部 2632 集已入库。",
      album="三体", album_id="1", done=2632, total=2632)
    assert len(sink.requests) == 1
    assert logs and "已推送" in logs[0]
    # 没订阅的事件不发送
    n("risk", "命中风控", "冷却 60 分钟", album_id="1")
    assert len(sink.requests) == 1


# ---------- 配置 ----------
def test_from_config_respects_switch_and_flags(tmp_path):
    cfg = Config()
    cfg.notify_enabled = False
    cfg.notify_url = "http://127.0.0.1:9/x"
    assert Notifier.from_config(cfg) is None

    cfg.notify_enabled = True
    cfg.notify_url = ""
    assert Notifier.from_config(cfg) is None

    cfg.notify_url = "http://127.0.0.1:9/x"
    cfg.notify_on_paused = False
    n = Notifier.from_config(cfg)
    assert n is not None
    assert n.wanted("album_done") and n.wanted("risk")
    assert not n.wanted("paused")


def test_patch_config_keeps_json_body_readable(tmp_path):
    """模板存进 config.toml 要能读回来，而且别被转义成一片反斜杠。"""
    cfg = tmp_path / "config.toml"
    cfg.write_text("# 注释\n[paths]\ndata_dir = \"x\"\n", encoding="utf-8")
    tpl = '{"title": "{t}", "content": "{log}"}'
    patch_config(cfg, {"notify": {"enabled": True, "url": "http://a/b",
                                  "body": tpl}})
    text = cfg.read_text(encoding="utf-8")
    assert f"body = '{tpl}'" in text            # 字面量字符串，不是 \" 转义
    assert load_config(str(cfg)).notify_body == tpl
    assert load_config(str(cfg)).notify_enabled is True


def test_patch_config_escapes_multiline_values(tmp_path):
    """字符串里有换行时必须转义，否则会把 TOML 写成两行、直接解析失败。"""
    cfg = tmp_path / "config.toml"
    patch_config(cfg, {"notify": {"body": '{"a": "1\n2"}'}})
    assert load_config(str(cfg)).notify_body == '{"a": "1\n2"}'
