# -*- coding: utf-8 -*-
"""Ting Reader 命名规范。

依据官方 FAQ（https://www.tingreader.cn/guide/faq）逐条对齐：

- **一本书 = 一个文件夹**，书名取自文件夹名
- 独立书籍：`书名 - 人名`；两项都明确时：`书名 - 作者 ／ 演播`
  （横线、斜线两侧允许空格；文件夹里的斜线必须用**全角** U+FF0F）
- **只有一个人名时，Ting 默认把它当作者**，即使它实际是演播名。
  所以缺作者时不要自己造「演播」字样，直接 `书名 - 演播名` —— 只支持
  演播参数的刮削源还会用这个名字给候选重排，反而更容易刮中。
- `书名 | 其他说明`：竖线后的内容自动忽略（`|` 在 Windows 里也是非法字符）
- 章节按**章节号**排序，标题文字里的数字不参与排序；`001 标题.m4a` 可用
- 超过 150 集用 `001-150/` 这样**纯区间**子目录分组，扫描时合并为同一本书；
  区间后面可以带任意说明，但区间前的书名用于区分书籍，所以这里不加书名
- 补零位数按**总集数**取（见 `index_width`）：2632 集用 `0001`，分组写
  `0001-0150`。否则 `999` 后面接 `1000` 会按字典序把第 1000 集排到最前

额外做两件喜马拉雅特有的事：

1. **清推广尾巴**。专辑里每一集都带 `（网剧-《进击的叶辰》TX正在热播！！！）`、
   `（点右上角订阅，快速获取最新章节）` 这种后缀，2632 集全都带。不清掉的话
   文件名又长又脏，刮削和搜索都会被污染。
2. **去掉标题里重复的书名+编号**。`上门龙婿001 受尽屈辱` 前面已经由我们补了
   `002 `，再保留标题里的 `上门龙婿001` 会变成 `002 上门龙婿001 受尽屈辱`。
   标题自带的编号还常常与专辑顺序不一致（片花占了一集），所以只信专辑顺序。
"""
from __future__ import annotations

import re

FULL_SLASH = "／"
GROUP_SIZE = 150
MIN_WIDTH = 3          # 最低三位；不足千集也用 001 这种可读形式
MAX_WIDTH = 6          # 防呆：再长的集数已经不是章节，是数据错误
_ILLEGAL = '<>:"|?*'
_WS = re.compile(r"\s+")

# 括号里出现这些词，说明是推广/运营话术，不是章节名
_PROMO_WORDS = (
    "网剧", "热播", "订阅", "点击", "关注", "抢先", "免费", "全集", "会员",
    "收听", "获取", "追更", "预约", "推荐", "广告", "福利", "上架", "连载",
    "打赏", "月票", "收藏", "更新", "正版", "独家", "爆款",
    # 运营话术（实战里一条一条撞出来的）
    "跳集", "漏集", "联系", "主页", "圈子", "动态", "迷路", "一波", "作品",
    "每日", "加群", "公众号", "直播间", "催更", "求票", "纠错", "未完待续",
)
# 行尾括号组：中文/英文/方头括号都算
_TAIL_BRACKET = re.compile(r"[（(【\[]([^（）()【】\[\]]*)[）)】\]]\s*$")
_LEAD_BRACKET = re.compile(r"^\s*[（(【\[]([^（）()【】\[\]]*)[）)】\]]")
_NUM_PREFIX = re.compile(
    r"^[\s\-_.·、:：]*(?:\d{1,6}|第[0-9零一二三四五六七八九十百千]{1,6}[集章回节话])"
    r"[\s\-_.·、:：]+")


def _tidy(text: str) -> str:
    """换成 Windows 可用、Ting 可识别的字符串（不做截断）。"""
    s = str(text or "").strip()
    # 不用 NFKC：它会把全角 ／ 和（）都折成半角，而 Ting 认的是全角斜线
    s = s.replace("/", FULL_SLASH).replace("\\", "＼")
    s = "".join(ch for ch in s if ch not in _ILLEGAL and ord(ch) >= 32)
    return _WS.sub(" ", s).strip(" .·")


def _is_promo(text: str) -> bool:
    return any(w in text for w in _PROMO_WORDS)


def _strip_one_bracket(text: str) -> str | None:
    """处理行尾一个括号组；返回新串，或 None 表示这个括号是正文别动。"""
    m = _TAIL_BRACKET.search(text)
    if not m:
        return None
    inner = m.group(1)
    segs = [x.strip() for x in re.split(r"[，,；;、/]", inner) if x.strip()]
    if not segs or not any(_is_promo(x) for x in segs):
        return None
    kept = [x for x in segs if not _is_promo(x)]
    head = text[:m.start()].rstrip(" -·、，,")
    if kept:
        return f"{head}（{'，'.join(kept)}）"
    return head


def strip_promo(text: str) -> str:
    """去掉行尾的推广括号组；括号里混着正文时只删推广的那几段。"""
    s = str(text or "").strip()
    for _ in range(8):
        out = _strip_one_bracket(s)
        if out is None or out == s:
            break
        s = out

    # 行首的【独家】【完结】之类同理
    m = _LEAD_BRACKET.match(s)
    if m and _is_promo(m.group(1)) and s[m.end():].strip():
        s = s[m.end():].lstrip()

    return s.strip(" -·、，,")


def clean_title(title: str, album_title: str = "") -> str:
    """章节名清洗：去推广尾巴、去重复的书名+编号。"""
    s = strip_promo(_tidy(title))
    # 竖线要在 _tidy 之前切：`|` 是非法字符，会在清洗时被直接删掉
    raw_album = str(album_title or "").split("|", 1)[0]
    core = strip_promo(_tidy(raw_album)).split(FULL_SLASH, 1)[0].strip()
    core = core.split("（", 1)[0].split("(", 1)[0].strip()
    if core and s.startswith(core):
        rest = s[len(core):]
        m = _NUM_PREFIX.match(rest)
        if m and rest[m.end():].strip():
            s = rest[m.end():].strip()
    return s


def safe_name(text, *, drop_after_pipe: bool = False, maxlen: int = 120,
              default: str = "untitled") -> str:
    """清洗并截断，用作文件夹/文件名。

    `default` 决定空值怎么表示：章节名给 "untitled"，作者/演播这类
    可选字段要给 ""（否则「没有演播」会被当成名叫 untitled 的演播）。
    """
    s = str(text or "").strip()
    if drop_after_pipe:
        s = s.split("|", 1)[0].strip()
    s = _tidy(s)
    if len(s) > maxlen:
        s = s[:maxlen].rstrip(" .·、，,")
    return s or default


def book_name(meta) -> str:
    """纯书名：竖线后的运营说明丢掉，用于标签的 album 字段。"""
    return safe_name(getattr(meta, "title", ""), drop_after_pipe=True,
                     maxlen=80, default="")


def album_folder(meta) -> str:
    """`书名 - 作者 ／ 演播`；缺项按 Ting 的官方兜底规则处理。"""
    title = book_name(meta) or "未命名"
    author = safe_name(strip_promo(str(getattr(meta, "author", "") or "")),
                       drop_after_pipe=True, maxlen=40, default="")
    narrator = safe_name(strip_promo(str(getattr(meta, "narrator", "") or "")),
                         drop_after_pipe=True, maxlen=40, default="")

    if author and narrator:
        return f"{title} - {author} {FULL_SLASH} {narrator}"
    if author:
        return f"{title} - {author}"
    if narrator:
        # 官方 FAQ：只有一个人名时 Ting 会把它当作者。这里不造「演播」字样，
        # 免得演播名里混进两个字；刮削源仍会用这个名字做候选重排。
        return f"{title} - {narrator}"
    return title


def index_width(total: int, *, minimum: int = MIN_WIDTH) -> int:
    """按总集数决定补零位数。

    三位在千集以内够用，一旦超过 999 就出问题：字典序把 `1000` 排在 `999`
    前面，播放器会认为第 1000 集在前。所以位宽必须跟着总集数走：
    2632 集 → 4 位（`0001`…`2632`），12000 集 → 5 位。

    用总集数的位数而不是最大序号的位数，是为了让同一专辑内**所有**文件位宽
    一致——混着 `0999` 和 `1000` 一样会乱序。
    """
    n = max(1, int(total or 0))
    return min(MAX_WIDTH, max(int(minimum), len(str(n))))


def track_filename(index: int, title: str, ext: str, *, width: int = MIN_WIDTH,
                   title_maxlen: int = 90) -> str:
    """`001 标题.m4a`。补零是必须的：`1,10,11,2` 的字典序会把人逼疯。"""
    ext = ext if ext.startswith(".") else f".{ext}"
    name = safe_name(title, maxlen=title_maxlen, default=f"第{int(index)}集")
    return f"{int(index):0{int(width)}d} {name}{ext}"


def group_dir(index: int, per_group: int = GROUP_SIZE,
              width: int = MIN_WIDTH) -> str:
    """超过 per_group 集时返回分组名，如 `001-150`（必须只有区间，不带书名）。

    位宽与章节文件名保持一致：2632 集时是 `0001-0150`，否则分组目录自身
    也会按字典序乱掉（`1000-1150` 会跑到 `151-300` 前面）。
    """
    start = ((max(1, int(index)) - 1) // per_group) * per_group + 1
    return f"{start:0{int(width)}d}-{start + per_group - 1:0{int(width)}d}"


def track_path(index: int, title: str, ext: str, *,
               total: int = 0, width: int | None = None,
               max_chars: int = 240) -> str:
    """相对专辑目录的章节路径；是否需要分组目录由 total 决定。

    `width` 不传时按 `total` 自动算，保证与同专辑其他文件一致。
    `max_chars` 约束的是**相对路径**的总长度，调用方应传入
    `Windows MAX_PATH - len(专辑目录绝对路径) - 余量`。中文按字符计数，
    Windows 的 260 也是字符数，所以直接比长度即可。
    """
    ext = ext if ext.startswith(".") else f".{ext}"
    w = int(width) if width else index_width(total)
    prefix = f"{int(index):0{w}d} "
    group = group_dir(index, width=w) + "/" if total > GROUP_SIZE else ""

    overhead = len(group) + len(prefix) + len(ext)
    allowance = max(12, int(max_chars) - overhead)
    if allowance > 90:
        allowance = 90

    # 还是超长就把标题继续砍，保证最终路径不越界
    while allowance > 8:
        path = group + track_filename(index, title, ext, width=w,
                                      title_maxlen=allowance)
        if len(path) <= max_chars or allowance <= 8:
            return path
        allowance -= max(4, (len(path) - max_chars))
    return group + track_filename(index, title, ext, width=w,
                                  title_maxlen=max(8, allowance))
