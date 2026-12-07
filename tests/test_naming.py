# -*- coding: utf-8 -*-
"""命名规则测试：直接照 Ting Reader 的 FAQ 逐条验。"""
from __future__ import annotations

from stillstream.domain.models import AlbumMeta
from stillstream.naming import (FULL_SLASH, album_folder, clean_title,
                                group_dir, safe_name, strip_promo,
                                track_filename, track_path)


def test_album_folder_uses_full_width_slash():
    meta = AlbumMeta(album_id="1", title="三体", author="刘慈欣", narrator="紫襟")
    assert album_folder(meta) == f"三体 - 刘慈欣 {FULL_SLASH} 紫襟"


def test_album_folder_without_narrator():
    meta = AlbumMeta(album_id="1", title="三体", author="刘慈欣")
    assert album_folder(meta) == "三体 - 刘慈欣"


def test_album_folder_without_author_keeps_single_name():
    """FAQ：只有一个人名时 Ting 会把它当作者，所以不要造「演播」两个字。"""
    meta = AlbumMeta(album_id="1", title="三体", narrator="紫襟")
    assert album_folder(meta) == "三体 - 紫襟"


def test_pipe_tail_is_dropped():
    """喜马拉雅专辑名常带 `| 精品广播剧…`，而竖线是 Windows 非法字符。"""
    meta = AlbumMeta(album_id="1", title="三体 | 精品广播剧，刘慈欣著",
                     author="刘慈欣", narrator="紫襟")
    assert album_folder(meta) == f"三体 - 刘慈欣 {FULL_SLASH} 紫襟"


def test_illegal_chars_removed_but_slash_preserved_as_full_width():
    assert safe_name("第 1 集: 科学/边界?") == "第 1 集 科学／边界"
    # 反斜杠换成全角，避免被当成目录层级；其余非法字符直接删
    assert safe_name('a<b>c"d\\e') == "abcd＼e"
    assert "<" not in safe_name("a<b>c")
    assert "|" not in safe_name("a|b")
    assert "\x00" not in safe_name("a\x00b")


def test_track_filename_is_zero_padded():
    assert track_filename(1, "科学边界", ".m4a") == "001 科学边界.m4a"
    assert track_filename(12, "量子纠缠", "mp3") == "012 量子纠缠.mp3"


def test_group_only_for_long_albums():
    assert track_path(5, "t", ".m4a", total=100) == "005 t.m4a"
    # 超过 150 集才分组，且分组名是三位数区间
    assert track_path(5, "t", ".m4a", total=300) == "001-150/005 t.m4a"
    assert track_path(160, "t", ".m4a", total=300) == "151-300/160 t.m4a"
    assert group_dir(1) == "001-150"
    assert group_dir(151) == "151-300"


def test_empty_title_falls_back():
    assert safe_name("   ") == "untitled"
    assert album_folder(AlbumMeta(album_id="1")) == "未命名"


def test_long_title_truncated():
    assert len(safe_name("长" * 500)) <= 120


# ---------- 喜马拉雅实际的脏标题（取自 33476331 的真实数据） ----------
def test_strip_promo_tail_entirely():
    raw = "上门龙婿001 受尽屈辱（网剧-《进击的叶辰》TX正在热播！！！）"
    assert strip_promo(raw) == "上门龙婿001 受尽屈辱"


def test_strip_promo_keeps_real_content_in_bracket():
    """括号里混着正文时只删推广的那几段，别把「欢乐集结」一起删了。"""
    raw = "上门龙婿片花（欢乐集结，网剧-《进击的叶辰》TX正在热播！！！）"
    assert strip_promo(raw) == "上门龙婿片花（欢乐集结）"


def test_strip_promo_subscribe_tail():
    raw = "上门龙婿002 现金一百亿（点右上角订阅，快速获取最新章节）"
    assert strip_promo(raw) == "上门龙婿002 现金一百亿"


def test_strip_promo_operational_tails():
    """这三条都是 33476331 的真实标题，运营话术随作者心情五花八门。"""
    cases = {
        "上门龙婿003 我试一试（点订阅不迷路，关注圈子获取最新动态）": "上门龙婿003 我试一试",
        "上门龙婿004 他是我老公（如有跳集、漏集，请联系主页群解决）": "上门龙婿004 他是我老公",
        "上门龙婿005 大逆不道(作品每日更新，免费的关注点一波）": "上门龙婿005 大逆不道",
    }
    for raw, want in cases.items():
        assert strip_promo(raw) == want, raw


def test_strip_promo_keeps_plain_bracket():
    """`（上）``（第二季）` 这类是正文，不能当推广词删掉。"""
    assert strip_promo("第3集 决战（上）") == "第3集 决战（上）"
    assert strip_promo("第4集 归途（第二季）") == "第4集 归途（第二季）"


def test_clean_title_drops_duplicated_book_name_and_number():
    """专辑顺序已经给了 002，标题里自带的 `上门龙婿001` 必须去掉。"""
    assert clean_title("上门龙婿001 受尽屈辱（网剧-《进击的叶辰》正在热播）",
                       "上门龙婿|至尊龙婿叶辰萧初然") == "受尽屈辱"
    assert clean_title("上门龙婿002 现金一百亿", "上门龙婿") == "现金一百亿"


def test_clean_title_keeps_name_when_number_alone():
    """整条标题只有一个编号时不能清空，否则章节名就丢了。"""
    assert clean_title("上门龙婿001", "上门龙婿") == "上门龙婿001"
    assert clean_title("上门龙婿片花（欢乐集结）", "上门龙婿") == "上门龙婿片花（欢乐集结）"


def test_clean_title_strips_chinese_chapter_number():
    assert clean_title("三体 第3集 科学边界", "三体") == "科学边界"


def test_track_path_respects_char_budget():
    """Windows MAX_PATH 是 260 字符，长标题必须按剩余空间砍。"""
    path = track_path(1234, "长" * 200, ".m4a", total=3000, max_chars=80)
    assert len(path) <= 80
    assert path.startswith("1201-1350/1234 ")
