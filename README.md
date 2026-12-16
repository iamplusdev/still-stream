# 喜马拉雅 · 静流下载器（Stillstream）

> **慢一点，一集不落。**
>
> 把一个喜马拉雅专辑，慢慢搬进你自己的书库。

[![CI](https://github.com/iamplusdev/still-stream/actions/workflows/ci.yml/badge.svg)](https://github.com/iamplusdev/still-stream/actions/workflows/ci.yml)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0--only-blue)](LICENSE)
![Python](https://img.shields.io/badge/python-%3E%3D3.11-3776ab)
[![Docker](https://img.shields.io/docker/pulls/iamplusdev/still-stream?logo=docker&label=iamplusdev%2Fstill-stream)](https://hub.docker.com/r/iamplusdev/still-stream)
[![官网](https://img.shields.io/badge/%E5%AE%98%E7%BD%91-still--stream-12545c)](https://iamplusdev.github.io/still-stream/)

静流是一个**个人自用**的喜马拉雅下载与归档工具：走 PC 桌面端通道，按码率挑最高音质，
按你自己的节奏慢慢下（默认 300 集/小时），撞到风控就停，下完自动整理成
「书名 - 作者 ／ 演播/0001 标题.m4a」——带标签、带封面，媒体库软件直接扫得动。

官网（安装、使用、截图都在上面）：<https://iamplusdev.github.io/still-stream/>

![控制台](docs/console.png)

两个外壳，同一个内核、同一个任务库：

| | Windows | Docker（NAS / 服务器） |
|---|---|---|
| 启动 | 双击 `stillstream-web.cmd` | `docker run …` / `docker compose up -d` |
| 界面 | 自动打开 `http://127.0.0.1:8765` | 浏览器开 `http://<NAS-IP>:8765` |
| 监听 | 仅本机 | `0.0.0.0`，建议配访问口令 |
| 适合 | 试音质、下一两本就听 | 挂机慢慢下完几百集 |

Windows 上下了一半，把 `data/` 和媒体库搬到 NAS，接着下不会重来。

---

## 目录

- [快速开始](#快速开始)（Docker / Windows / Linux，第一次填 Cookie）
- [为什么叫「静流」](#为什么叫静流)
- [能做什么](#能做什么)（相对两个上游新增的七件事）
- [项目参考与致谢](#项目参考与致谢)
- [命令一览](#命令一览) · [命名与归档](#命名与归档) · [配置](#配置)
- [常见问题](#常见问题)
- [项目结构](#项目结构) · [开发](#开发) · [发布（打标签即发版）](#发布打标签即发版) · [官网](#官网)
- [从 `xmd-archive` 升级](#从-xmd-archive-升级) · [合规与免责](#合规与免责)

---

## 快速开始

### Docker（NAS / 服务器，最省事）

镜像已发布到 Docker Hub：[`iamplusdev/still-stream`](https://hub.docker.com/r/iamplusdev/still-stream)
（`latest` 跟主干，另有 `0.2.14` / `0.2` 版本 tag）。

```bash
mkdir -p ~/still-stream/{config,data,library}
docker run -d --name still-stream --restart unless-stopped \
  -p 8765:8765 \
  -e TZ=Asia/Shanghai \
  -e STILLSTREAM_WEB_TOKEN='换成你自己的口令' \
  -v ~/still-stream/config:/config \
  -v ~/still-stream/data:/data \
  -v ~/still-stream/library:/library \
  --memory 512m \
  iamplusdev/still-stream:latest
```

浏览器打开 `http://<NAS-IP>:8765`，设置页填 Cookie 保存即可——**不必提前准备
`config.toml`**：没有配置文件时按内置默认值跑，点一次「保存设置」才会在 `/config`
里生成一份（只写你改过的项）。

三个挂载各有分工：`/config` 放配置（Cookie、音质、限速、访问口令），`/data` 放任务库
`tasks.db` 和正在下的音频，`/library` 是媒体库——Ting Reader 之类直接扫这里，
也可以指到你 NAS 上已有的目录。**一本专辑的章节全部下完，才整体从 `/data` 搬进
`/library`**（对账干净了才搬，细节见[「先暂存、整本入库」](#2-先暂存整本入库)）。

用 compose 的话（从源码构建，或删掉 `build:` 四行直接拉镜像）：

```bash
git clone https://github.com/iamplusdev/still-stream.git && cd still-stream
mkdir -p config data library
cp config.example.toml config/config.toml     # 填 [cookie] value；也可跳过，用网页填
docker compose up -d --build
```

compose 里钉的是**版本号**（`image: iamplusdev/still-stream:0.2.14`），不是 `latest`：
照它起的人今天和三个月后拉到的是同一份镜像，回滚才有意义。升级时把那一行改成新版本再
`docker compose pull`——写漏了 CI 会拦住发版（见 [发布](#发布打标签即发版)）。

镜像清单含 `linux/amd64` 与 `linux/arm64` 两种架构，打标签时由 CI 一起构建。
树莓派这类 `armv7` 板子没有预编译的 `curl_cffi` 轮子，自己构建时加
`--build-arg WITH_TLS=0` 退回 `requests`（功能不受影响，只是少了真实 TLS 指纹）。

### 源码安装

需要 **Python ≥ 3.11**（用到 `tomllib`，3.11 才进标准库；镜像里是 3.12）。

#### Windows

```bat
python -m pip install -e .
```

然后双击 `stillstream-web.cmd`（控制台）或 `stillstream.cmd`（命令行）。两个 `.cmd`
会优先用安装时记录的 Python 解释器，PATH 上没有 `python` 也能跑。

#### Linux / macOS

```bash
python3 -m pip install -e ".[tls]"    # 装 curl_cffi 拿真实 TLS 指纹
stillstream doctor                    # 自检：Cookie、登录态、传输指纹、签名
```

### 第一次用：把 Cookie 填进去

登录 [喜马拉雅网页版](https://www.ximalaya.com)，F12 → Network → 随便点一个
`ximalaya.com` 请求 → 复制整条 `Cookie`。四种填法选一种：

| 方式 | 怎么做 |
|---|---|
| 网页（推荐） | 设置 → 账号与网络 → 粘进 Cookie → 保存 |
| PC 客户端（免抓包） | 官方客户端已登录时：控制台跑在 Windows 本机点「从本机 PC 客户端读取」；NAS / 远程部署点「导入 PC 客户端数据库…」，选 PC 上的 `%APPDATA%\Ximalaya SetUp\db\xima.db` |
| 配置文件 | `config.toml` 里 `[cookie] value = "…"` |
| 环境变量 | `STILLSTREAM_COOKIE='…'`（容器里用 `-e`） |

PC 上也有这套工具时最省事：在 PC 执行 `stillstream cookie`，整串 Cookie 直接进剪贴板，
到 NAS 控制台的 设置 → 账号与网络 → Cookie 粘贴保存即可
（`--no-copy` 只打印不碰剪贴板，`--db` 指定库文件位置）。

电脑上**只装了官方 PC 客户端、没装这套软件**也行：打开 PowerShell（Win + X → 终端），
执行这一条（官网部署后可用；只用 Windows 自带的 `winsqlite3.dll`，不装 Python、不抓包）：

```powershell
& ([scriptblock]::Create([Text.Encoding]::UTF8.GetString((iwr https://iamplusdev.github.io/still-stream/get-cookie.ps1 -UseBasicParsing).RawContentStream.ToArray()).TrimStart([char]0xFEFF)))
```

（官网把 `.ps1` 当二进制下发，`irm` 拿到的是 `byte[]`，命令里按 UTF-8 解码并去掉 BOM。）

不联网就把仓库里的 [`tools/get-cookie.ps1`](tools/get-cookie.ps1) 整段贴进 PowerShell 回车
（`-NoCopy` 只打印不写剪贴板）。脚本读 `%APPDATA%\Ximalaya SetUp\db\xima.db`（客户端开着就
连 `-wal` / `-shm` 一起拷副本），打印整串 Cookie 并复制到剪贴板，到 NAS 控制台粘贴保存即可。

<details>
<summary>展开：整段粘贴的 PowerShell 脚本（与 tools/get-cookie.ps1 相同）</summary>

```powershell
# 独立版：从本机喜马拉雅 PC 客户端读登录 Cookie，打印并复制到剪贴板。
# 不依赖 stillstream / Python，只用 Windows 自带的 PowerShell 和 winsqlite3.dll。
# 用法：整段贴进 PowerShell 回车；或 powershell -ExecutionPolicy Bypass -File get-cookie.ps1
# 参数：-NoCopy 只打印不写剪贴板
param([switch]$NoCopy)

& {
    $ErrorActionPreference = 'Stop'

    $db = Join-Path $env:APPDATA 'Ximalaya SetUp\db\xima.db'
    if (-not (Test-Path -LiteralPath $db)) {
        Write-Host "找不到 $db"
        Write-Host '请确认这台电脑已安装并登录官方喜马拉雅 PC 客户端。'
        return
    }

    # 客户端开着时库可能是 WAL 模式：连同 -wal / -shm 拷一份到临时目录再读，不锁客户端
    $tmp = Join-Path $env:TEMP ('xima-cookie-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    $cookie = $null
    $err = $null
    try {
        Copy-Item -LiteralPath $db -Destination (Join-Path $tmp 'xima.db')
        foreach ($suffix in '-wal', '-shm') {
            $side = $db + $suffix
            if (Test-Path -LiteralPath $side) {
                Copy-Item -LiteralPath $side -Destination (Join-Path $tmp ('xima.db' + $suffix))
            }
        }

        if (-not ('XimaCookie' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class XimaCookie {
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_open_v2(byte[] filename, out IntPtr db, int flags, IntPtr vfs);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_close(IntPtr db);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_prepare_v2(IntPtr db, byte[] sql, int nByte, out IntPtr stmt, IntPtr tail);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_step(IntPtr stmt);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern IntPtr sqlite3_column_text(IntPtr stmt, int index);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_column_bytes(IntPtr stmt, int index);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_finalize(IntPtr stmt);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern IntPtr sqlite3_errmsg(IntPtr db);

    private static byte[] Utf8z(string text) {
        byte[] raw = Encoding.UTF8.GetBytes(text);
        byte[] z = new byte[raw.Length + 1];
        Array.Copy(raw, z, raw.Length);
        return z;
    }

    private static string ErrorText(IntPtr db) {
        return Marshal.PtrToStringAnsi(sqlite3_errmsg(db));
    }

    private static string ColumnText(IntPtr stmt, int index) {
        IntPtr ptr = sqlite3_column_text(stmt, index);
        if (ptr == IntPtr.Zero) return "";
        int n = sqlite3_column_bytes(stmt, index);
        byte[] buf = new byte[n];
        Marshal.Copy(ptr, buf, 0, n);
        return Encoding.UTF8.GetString(buf);
    }

    public static string Read(string path) {
        IntPtr db;
        // 0x00000002 = SQLITE_OPEN_READWRITE（读的是临时副本，能让 SQLite 自行合并 -wal）
        int rc = sqlite3_open_v2(Utf8z(path), out db, 0x00000002, IntPtr.Zero);
        if (rc != 0) throw new Exception("打不开客户端数据库：" + ErrorText(db));
        try {
            IntPtr stmt;
            byte[] sql = Encoding.UTF8.GetBytes(
                "SELECT name, value FROM Cookie WHERE value IS NOT NULL AND value != '' " +
                "AND domain LIKE '%ximalaya.com'");
            rc = sqlite3_prepare_v2(db, sql, sql.Length, out stmt, IntPtr.Zero);
            if (rc != 0) throw new Exception("读不了 Cookie 表：" + ErrorText(db));
            try {
                List<string> pairs = new List<string>();
                bool hasToken = false;
                while (sqlite3_step(stmt) == 100) {
                    string name = ColumnText(stmt, 0).Trim();
                    string value = ColumnText(stmt, 1).Trim();
                    if (name.Length == 0 || value.Length == 0) continue;
                    pairs.Add(name + "=" + value);
                    if (name.EndsWith("&_token")) hasToken = true;
                }
                if (pairs.Count == 0)
                    throw new Exception("客户端库里没有 Cookie：请先在 PC 客户端登录一次");
                if (!hasToken)
                    throw new Exception("缺少 1&_token：请先在 PC 客户端重新登录；若客户端开着，先完全退出（含托盘）再试");
                return string.Join("; ", pairs.ToArray());
            } finally {
                sqlite3_finalize(stmt);
            }
        } finally {
            sqlite3_close(db);
        }
    }
}
'@
        }

        $cookie = [XimaCookie]::Read((Join-Path $tmp 'xima.db'))
    } catch {
        $err = $_.Exception.Message
        if ($_.Exception.InnerException) { $err = $_.Exception.InnerException.Message }
    } finally {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }

    if ($err) {
        Write-Host "[error] $err"
        return
    }

    Write-Host ''
    Write-Host ("已读取 Cookie（{0} 字符）" -f $cookie.Length)
    if ($NoCopy) {
        Write-Host '（-NoCopy：未写剪贴板，手动选中下面那行复制）'
    } else {
        $cookie | Set-Clipboard
        Write-Host '已复制到剪贴板：到 NAS 控制台的 设置 → 账号与网络 → Cookie 粘贴整串后点保存。'
    }
    Write-Host ''
    Write-Host $cookie
}
```

</details>

填完跑一次 `stillstream doctor`，四项都打勾就可以入队了。

```bash
stillstream probe 836788992        # 标定音质：这集到底能给到哪一档
stillstream add 33476331           # 加入队列（可一次给多个 ID）
stillstream run 33476331 --limit 3 --dry-run   # 只看计划和落盘路径
stillstream run 33476331 --limit 3             # 真下 3 集，看看风控反应
stillstream run                    # 探完水再跑整个队列
```

中断了直接重跑同一条命令，**已完成的不会重下**，`Ctrl-C` 也安全。

---

## 为什么叫「静流」

这个项目最花心思的地方不是「能下」，而是**克制**：只走 PC 通道、按码率排序而不是取
服务端返回的第一个、每小时限 300 集、撞风控冷却 60~75 分钟、连续 3 次直接熔断。
不抢带宽、不和风控硬碰，像水一样慢慢流，最后沉成一座书库。

英文 **Stillstream** 把 still water 和 stream 叠在一起——它本来也是一条
`play → audio → 文件` 的流式管道。

---

## 能做什么

### 1. 归档层（两个上游都没有）

- **命名清洗**：按括号分段去掉运营尾巴（`（网剧-《进击的叶辰》正在热播！！！）`），
  混着正文时只删推广那几段；标题里重复的书名编号（`上门龙婿001`）也去掉。
- **编号位宽跟着总集数走**：2632 集用 `0001`…`2632`，分组目录同步 `0001-0150/`。
  固定三位的话 `1000` 会被字典序排到 `999` 前面——2632 集不用手工改名。
- **标签 + 封面**：MP4 原子 / ID3v2.4，写标题、专辑、艺术家、音轨号、流派、
  回溯注释 `ximalaya:<albumId>/<trackId>`，内嵌封面并存 `cover.jpg`。
- **按真实容器改后缀**：上游按 `Content-Type` 猜后缀，会把 MP3 存成 `.mpeg`；
  这里用 `mutagen` 嗅探真实格式——纯 Python，NAS 上不用装 ffmpeg。
- **`renumber`**：命名规则改了、或从别的工具搬来一堆文件，只改名不重下。

### 2. 先暂存、整本入库

配了媒体库目录（`[paths] library_dir` 或 `--library`）之后，音频**不会**边下边往
媒体库里塞，而是先在 `/data/staging` 里下完：

1. 每集写成 `03 标题.m4a.part`，收完才改名——扫描器永远看不到半个文件；
2. 这张专辑的待下、待重试都清零（`forbidden` / `skipped` 不挡，会员专享本来
   就下不动），才开始收尾；
3. 收尾先**三方对账**：章节清单 × 每集状态 × 磁盘。状态说 done、文件却不
   在的集退回队列重下一轮（这种「幽灵集」正是「一个专辑中间少几集」的元凶）；
4. 对账干净了，整本搬到媒体库、写标签、嵌封面，`tasks.db` 里的路径同步改成
   库里那条，然后推一条「已入库」。

这么做是因为 Ting Reader 这类扫描器看的是**目录快照**：边下边写，用户读到的
是一本 150 集里只躺 3 集、还夹着 `.part` 的残书；而 2632 集的整本等全部下完
才出现，通常要几天。两者的取舍是——一本书要么完整出现，要么先不出现。

想提前读已下的章节，用 `stillstream archive <albumId>` 手动入库一次，
缺的下完会自动补齐。对账结果也能单独看：`stillstream gaps <albumId>`。

暂存区所在分区有**余量下限**（`[paths] min_free_gb`，默认 2 GB，0 = 不检查）。
低于下限就不开跑、也不硬写：一集都不试，任务留在队列里等腾出空间，日志里
写明剩多少、下限多少，并列出三条腾地方的路。这条闸是为了避开以前那种
「盘满了 → 每集都失败 → 次数被扣光 → 只能 `--requeue` 一条条捞回来」的结局；
跑到一半盘满也一样，停在集边界，**不扣任何一集的次数**。当前余量在
`stillstream doctor` 和设置页「目录」里都能看到。

### 3. 限速与风控

三层闸串联，每层都可能让请求先等一等：

1. **配额**：滑动一小时窗口，满 `per_hour`（默认 300 集）就睡到最早那笔滑出窗口；
2. **抖动**：曲间 9~16s 随机，均值 12.5s ≈ 288 集/h——固定间隔的流量特征太整齐；
3. **冷却**：命中风控整批停 60~75 分钟（区间内随机，避免每次都在同一秒回来）。

连续 3 次命中就**熔断本轮**，存好进度退出，不硬撑；中间成功一次即清零。
熔断不只是「停这一轮」：它会**拉闸停手**，默认 4 小时（`trip_cooldown_min`），
再熔断一次翻倍、封顶一天。闸门期间一个请求都不发，状态栏显示「风控停手」
和可重试时间；闸门记在任务库里，`loop` 模式换进程、命令行重跑都认得，
不会重启即重置。刚换过 Cookie 想立刻重试，点一次「开始下载」即可清闸。

另外章节列表按 `sync_minutes`（默认 60 分钟）节流——2632 集的列表要 89 次请求，
每半小时重拉一次就是白烧配额。

> 上游 JS 版的 `-s` 是「0.5~5s/曲」，均值 2.75s ≈ **1300 曲/h**，而它自己
> README 写的封控线是 400/h。「开了慢速还是被风控」不是运气问题。

### 4. 队列与任务状态机

- 多专辑队列，按入队顺序串行跑（并发会混淆风控信号，也分不清是哪本专辑惹的）；
- `running / pending / paused / failed / done` 状态落 SQLite，**每集落地后才写库**，
  不会出现「库里说完成、磁盘上没有」；
- **状态自愈**：进程被杀后残留的 `running` 会在下次启动时接回 `pending`；
  这之前页面会把它标成「已中断」而不是假装还在下，点「继续」就能接回；
  暂停的任务在「开始下载」时恢复；失败章节按 `tries` 上限重试，撞满的不再重锤；
- 暂停/继续/停止可作用于**整条队列**，也可以对单个任务操作；
- **顺序可以手动改**：任务卡拖拽、卡上的「↑ 置顶」按钮（手机上没有拖拽，靠它），
  或 `stillstream order <albumId> top|up|down|bottom`。顺序只存 `order_no` 一列，
  每次提交都按完整顺序重写全表——老库里一堆 `order_no=0` 也不会排不动；
- `--limit N` 是**整轮共享的预算**（跨专辑递减），不是每张专辑都给 N 集。

### 5. Web 控制台

- **先识别、再入队**：粘贴专辑 ID 或链接，先显示标题、封面、集数、音频总量、
  预计下载时长；确认无误再点「加入队列」。批量粘贴支持多个，一次识别成卡片。
- **界面照 Ting Reader 的气质做**：左侧固定侧栏（品牌 / 任务·日志 / 设置 / 状态与
  版本），右侧单一滚动区；天蓝主色、浅底白卡、16px 圆角、低对比阴影，层级靠字号
  与留白拉开。窄屏时侧栏整体折成顶部横条、导航收成图标，不复制 DOM。
- **每个任务自己一套按钮**：任务卡上的「开始 / 暂停 / 删除」只作用这一张；线程正忙时
  点「开始」不会打断当前专辑，只把它排到队首。
- 指标条是五个卡：总进度环（百分比 + 已完成集数）与「任务 / 已完成 / 待下载 / 本小时」
  四格，每格带图标块和贴底细进度线；正在下载收成一条「最近播放」式的卡片
  （图标块 · 书名 · 第几集 · 细进度条）。
- 任务卡左边是封面缩略图（没有封面时按 albumId 定色的首字块，不发外部请求），
  中间是书名、作者 · 演播、集数与预计剩余，底部一条进度线；右边是
  「置顶 / 开始或暂停 / 删除」，从左边的抓手拖卡片就能改下载顺序，松手即生效。
- **任务列表默认只看「进行中」**：标题右边是三段筛选（进行中 / 已完成 / 全部），
  数量直接标在按钮上。下完的书会自动归到「已完成」，不再把还要盯的那几张挤到
  首屏外；选过的口径记在浏览器里，刷新还是它。
- **哪几集失败了，点开就能看**：任务卡上出现红色「N 集失败」时，点它从右侧滑出
  集级抽屉——每一行是集号、标题、失败原因（断流带字节数、地址鉴权被拒、尺寸不符）、
  已试次数，撞满重试上限的行会标红。行尾两个操作：**「重试」**只把这一集清回队列、
  **「删断点重下」**连那个 `.part` 一起删掉（对端不认 Range 时，留着断点每轮只能换回
  同一个前缀，删了反而可能一条连接下完）。抽屉里按「失败 / 待下载 / 全部」切口径，
  全部一次最多列 200 行并报出总数。
- **长队列工具条**：任务多起来之后，筛选胶囊下面单独一行——按书名 / 作者 / 编号 /
  目录搜索（多关键词空格分开，全部命中才显示）、「只看有失败」、「排序模式」（卡片上
  直接铺开置顶 / 上移 / 下移 / 置底，触屏也能排，不用拖拽）、队列导出 / 导入 JSON；
  「全部」口径下已完成默认折叠成一行「展开已完成（N 本）」，单页最多渲染 50 张卡，
  余下的用「显示更多」翻。排序模式与折叠状态记在浏览器里。
- **搜索专辑**：在「新增专辑」面板里直接按书名 / 作者搜，结果卡片可单本或全部加入
  队列（接口不在公开文档里，失败时把真实原因显示出来，不假装「没搜到」）。
- **登录态 / 磁盘提示条**：下载因 Cookie 失效被拒时，任务页顶部出现「登录态失效，
  下载已停手」并带「去更新 Cookie」直达设置分区；工作目录余量低于下限时同样出现
  「磁盘空间不足」与「调整目录设置」。
- **Cookie 校验**：设置页「账号与网络」点「校验 Cookie」，用已保存的 Cookie 调一次
  账号接口，显示昵称 / UID / VIP 状态或明确的失效原因；重新保存 Cookie 后自动清掉旧结果。
- **自动调度 · 下载时段**：`[schedule] window = "23:00-07:00"`（支持跨零点）只在窗口
  内下载，窗口外线程待命（phase=offhours），任务页提示「非下载时段，约 HH:MM 继续」。
- **书籍级维护**：集级抽屉底部多了「重试失败集」（只把失败集清零放回队列，不动已完成
  集）、「重新对账」（校验磁盘文件 + 重新拉取线上章节目录，缺文件的退回待下载、线上
  新增的补齐）、「重排编号」（先预演再确认执行，只改文件名不动音频内容）。
- **设置增强**：消息推送支持 Bark / ntfy / 企业微信 / 飞书 / 通用 JSON 快速模板，
  占位符可点击插到光标处；保存前会校验端口范围、间隔上下限、下载时段格式与推送地址；
  监听地址 / 端口 / 口令改动时字段旁亮「重启后生效」；支持「恢复默认值」与配置
  导出 / 导入（**不含** Cookie 与访问口令）。
- **日志增强**：级别筛选（全部 / 提醒+，只看 warn / error / stop）、关键词搜索、
  匹配计数、复制与下载当前筛选后的日志；往上滚查看历史时自动滚动自动取消，新日志在
  底部累计成「↓ N 条新日志 · 回到底部」，点一下恢复贴底。
- **剩余体积估算**：队列与任务卡按已下载集的平均大小估算剩余体积（`剩余约 1.2 GB`），
  下完显示总大小。
- **PWA 与升级提醒**：提供 manifest、Service Worker 离线壳（`/api/*` 永远直连）、
  SVG / 256px PNG 图标，安全上下文（HTTPS 或 localhost）下可「添加到主屏幕」；
  启动时查一次 GitHub 最新版本，有新版本才在侧栏版本号旁亮徽章，点开打开发布页。
- 设置页左栏分区、右栏表单，底部保存条横贯内容区并贴住窗口底边，改完即写
  `config.toml`（保留原行尾）；日志页增量拉取、自动滚动可关。
- 轮询走单接口 `/api/board` 并带 `rev` 指纹，数据没变只回「没变」；标签页切到后台
  就停掉轮询，回来先强制取一次——不为一屏看不见的界面白烧请求；
  任务列表按 `albumId` 复用节点，不整块重画。
- 无构建步骤：`ui.html` + `ui.css` + 入口 `ui.js`，页面逻辑按原生 ES module
  拆在 `web/ui/`（`core` / `jobs` / `search` / `tracks` / `settings` / `logs` / `board`），标准库直接托管。

### 6. 消息推送

一条消息 = 往 URL POST 一次 body，任何「POST 一段 JSON」的服务都能接
（自建机器人 / Bark / Server酱 / ntfy / 飞书）。设置页带 Bark / ntfy / 企业微信 /
飞书 / 通用 JSON 的快速模板，模板支持占位符
`{t}` `{log}` `{level}` `{event}` `{album}` `{done}` `{total}` `{left}` `{failed}`
`{forbidden}` `{cooldown}` `{elapsed}` `{time}`，发送失败只丢这一条，不拖住下载。
同一事件对同一本书 90 秒内重复触发会合并跳过（`test` 不参与去重），免得短时间连推几条。

### 7. 纯 Python，不需要 Node 和浏览器

签名（付费集 `baseInfo` 要真实设备指纹）在本地用 Python 生成，不依赖 Chrome
Profile、也不需要 Node sidecar。整个项目只用标准库 + `requests` / `pycryptodome` /
`mutagen`，可选 `curl_cffi` 拿真实 TLS 指纹。

---

## 项目参考与致谢

静流不是任何一个上游的 fork，而是**按模块取货**：接口口径、解密、签名搬过来，
归档层、限速器、任务库、控制台是自己写的。原料来自这三个地方：

| 来源 | 取用了什么 | 许可 |
|---|---|---|
| [844704781/ximalaya_downloader](https://github.com/844704781/ximalaya_downloader) | 章节列表接口口径（`mobile/v1/album/track`）、错误码语义（`999` / `1001` / `924` / `403`）、双通道降级经验、两年多的对抗实测结论 | AGPL-3.0 |
| [aLIEz233/Ximalaya-Downloader-Next](https://github.com/aLIEz233/Ximalaya-Downloader-Next) | 纯 Python 的 `py_sign`（数划算 hdaa 上报换 `cadd&&sid`）、`decoder`（置换表 / 双轮 XOR / AES 密钥）、按「码率 → 编码」排序的选质算法、`.part` Range 续传与原子落盘思路 | AGPL-3.0 |
| **Ting Reader** | 媒体库目录与命名约定（`书名 - 作者 ／ 演播`、`001-150/` 区间子目录等），按官方 FAQ 逐条实现 | 约定，非代码 |

两者强项几乎不重叠：JS 版有两年对抗积累但缺归档质量，Python 版分层干净、
纯 Python 签名免浏览器但标注 WIP。所以取货比 fork 任何一个都便宜——
真正需要新写的只有**归档层 + 限速器 + 调度 + 控制台**。

> **许可**：因为移植了 AGPL-3.0 的签名与解码实现，本仓库也是
> **AGPL-3.0-only**（见 [LICENSE](LICENSE)）。个人自用无影响；若部署成对他人
> 提供服务的网站，必须向使用者提供完整源码。

---

## 命令一览

| 命令 | 作用 |
|---|---|
| `doctor` | 自检配置与链路（`--sign` 顺带测一次签名上报） |
| `cookie` | PC 上执行：读本机官方 PC 客户端的会话 Cookie，打印并复制到剪贴板（`--no-copy` / `--db`） |
| `probe <trackId>` | 列出某集全部可用音质档位（`--levels 0,1,2,3` 标定付费档位） |
| `fetch <trackId>` | 下载单集，验证音质/链路（`--dry-run` 只列地址） |
| `album <albumId>` | 列出专辑章节与元信息 |
| `add <albumId…>` | 加入下载队列（`--no-fetch` 不查元信息） |
| `jobs` | 查看任务队列与进度（`--json`） |
| `order <albumId> <top\|up\|down\|bottom>` | 手动调队列顺序（网页上拖卡片是同一件事） |
| `gaps [albumId]` | **缺集定位**：任务库 × 磁盘三方对账，列出该有没有的集和原因（`--all` / `--json` / `--repair`） |
| `run [albumId]` | 给专辑下这一张；不给则跑完整个队列 |
| `pause` / `resume` | 暂停 / 恢复（可按专辑，也可整队） |
| `rm <albumId>` | 删除任务（`--with-files` 连文件一起删） |
| `renumber <albumId>` | 按当前规则重排编号（只改名，不重下） |
| `archive <albumId>` | 手动归档进媒体库：整本下完后会自动做，这条用来提前入库 |
| `web` | 启动浏览器控制台（`--host` `--port` `--open` `--no-autostart`） |

常用 `run` 参数：

| 参数 | 作用 |
|---|---|
| `--limit N` | 本次总共最多处理 N 集（队列模式下跨专辑共享） |
| `--per-hour N` | 每小时**集数**上限，默认 300 |
| `--gap 9,16` | 曲间随机间隔秒 |
| `--staging PATH` | 原始落盘目录，默认 `data_dir/staging` |
| `--library PATH` | 媒体库目录：整本下完后整体入库并写标签 |
| `--no-sync` | 用任务库缓存，跳过章节列表刷新 |
| `--requeue` | 把失败章节重新排队（清零重试次数） |

---

## 命名与归档

```
媒体库/上门龙婿 - 经致听书/0001-0150/0001 上门龙婿片花（欢乐集结）.m4a
媒体库/上门龙婿 - 经致听书/0001-0150/0002 受尽屈辱.m4a
```

| 情况 | 文件夹名 |
|---|---|
| 作者 + 演播都有 | `书名 - 作者 ／ 演播` |
| 只有作者 | `书名 - 作者` |
| **只有演播** | `书名 - 演播名`（Ting FAQ 说「只有一个人名时默认存为作者」，所以不加「演播」二字） |
| 都没有 | `书名` |

- `书名 | 附加说明` 里竖线后的内容丢弃；
- 超过 150 集自动进 `0001-0150/` 区间子目录，扫描时合并成同一本书；
- 文件名按剩余路径空间动态截断，保证 Windows 下不撞 260 字符上限。

写入的标签：标题=清洗后章节名，专辑=书名，艺术家/专辑艺术家=作者（缺则演播），
音轨=`序号/总集数`，流派=喜马拉雅分类，注释=`ximalaya:<albumId>/<trackId>`，
封面=内嵌 + `cover.jpg`。

---

## 配置

复制 `config.example.toml` 为 `config.toml`。优先级：**命令行 > 环境变量 > config.toml > 内置默认**。

| 段 | 关键项 |
|---|---|
| `[cookie]` | `value` 直接粘 Cookie，或 `file` 指向文件 |
| `[quality]` | `prefer` = high/standard/low；`level` 付费档位申请值（默认 3） |
| `[net]` | `impersonate`（默认 `chrome146`）、`timeout`（音频流）、`api_timeout`（接口，0=自动；设置页可改） |
| `[sign]` | `device_info` 自定义设备指纹，不填用内置模板 |
| `[rate]` | `per_hour` 300、`gap_min/max` 9/16、`sync_minutes` 60 |
| `[risk]` | `cooldown_min/max` 60/75、`max_streak` 3、`trip_cooldown_min` 240 |
| `[paths]` | `data_dir`（`~/.still-stream`）、`library_dir`、`staging_dir`、`min_free_gb`（暂存区余量下限，默认 2，0=不检查） |
| `[web]` | `host` `port` `token` `auto_start` `idle_seconds` |
| `[notify]` | `enabled` `url` `body` 模板与各事件开关 |
| `[schedule]` | `window` 允许下载的时段（如 `23:00-07:00`，留空 = 全天，支持跨零点） |

环境变量同名加前缀：`STILLSTREAM_COOKIE`、`STILLSTREAM_WEB_PORT`、
`STILLSTREAM_DATA_DIR`、`STILLSTREAM_CONFIG`……

### 设备指纹：采一份自己的

不配 `device_info` 时用的是**内置模板**，它里面的 canvas 指纹（`acd`）和 GPU
编号（`adi`）都来自模板作者那台机器——所有用户上报的是同一份，这是设备维度上
最容易被归到同一族的特征。自己采一份就能脱离。

（`HW5` 这个「硬件指纹」不算：它跟 OS 和浏览器大版本走，同型号机器本来就会撞，
换窗口尺寸、换 UA、换 profile 都一样，不必拿它判断「有没有换成功」。）

1. 用**日常使用的 Chrome** 打开 <https://www.ximalaya.com/>，不要用无痕窗口；
2. `F12` → **Console**，把 `tools/collect-device-info.js` 的全部内容粘进去回车。
   第一次粘贴 Chrome 会拦一下（防钓鱼），按提示手输 `allow pasting` 再粘；
3. 控制台会打印摘要并下载 `device-info.json`。摘要里 **`canvas指纹` / `GPU编号`
   必须是「有」**——采到一半就导出的话这两项是空的，那份文件比不换还糟；
   真遇到就刷新页面、等十几秒再采一次；
4. 把文件放到**数据目录**：
   - Docker：宿主机 `./data/`（容器内 `/data/`）
   - Windows：`C:\Users\<你>\.still-stream\`
   - Linux/macOS：`~/.still-stream/`
5. `stillstream doctor` 的「设备指纹」一行会从「未提供」变成文件路径，就认到了。

不用改 `config.toml`——数据目录下有 `device-info.json` 会自动使用。想放别处就
写 `[sign] device_info = "/path/to/device-info.json"`。

采到的摘要是诊断用的，完整文件是**你的浏览器环境信息**，别外传、别提交到仓库
（`.gitignore` 已挡 `device-info*.json`）。换浏览器、换机器、Chrome 大版本更新
之后建议重采一次。

---

## 常见问题

**下载很慢，能加速吗？**
能，但不建议。`--per-hour 600 --gap 2,4` 是平台的封控线以内偏上的值；再快就是在赌
账号。真要快，宁可多挂几天——一晚上 300 集已经够听很久了。

**报 403 / 提示登录态失效？**
Cookie 掉了。重新从浏览器复制一条整串 Cookie（只复制 `1&_token` 之类单个值不行），
在设置页覆盖保存，然后 `stillstream doctor` 复查。

**日志里 `Timeout: Failed to perform, curl: (28) Operation too slow`，然后「本轮异常」？**

CDN 那头 30 秒没吐数据。`[net] timeout = 30` 是**「N 秒没有数据」**，不是整集的总时长，
所以大文件慢慢传并不会触发它——触发它的都是真的卡住。

**取地址**的 JSON 接口用的是另一档超时（`[net] api_timeout`，0 = 自动 = `min(timeout, 12)`）：
接口正常 1 秒内就有响应，给它 30 秒只会让「通道断了」晚 25 倍被发现。所以日志里
「请求超时（12 秒无数据）」说的是取地址那一步，「请求超时（30 秒无数据）」说的是音频流。
这一档可以在**设置页 → 账号与网络**里改（填 0 = 自动，下面会显示当前生效秒数）；
旁边那个「音频流超时」就是 `[net] timeout`，想更宽容也在这里调，不用改文件。

0.2.5 及以前，这类异常会以 curl 原样穿过降级链，把**整轮**下停（日志里还只有一句
curl 原文，看不出是网络问题）。0.2.6 起只算这一集失败：换下一个地址重试，本轮继续；
`.part` 留着，下一轮从断点续传，不白下已经收到的字节。想更宽容就把 `[net] timeout`
调大（例如 60），代价是碰上真死的链接要多等一会儿。

如果连着好几集都是取地址超时，那是**通道**问题而不是这几集的问题：现在会连续
5 集后停手、把任务放回队列，下一轮自动重试，也不扣这几集的重试次数。想确认是
「出口 IP 被静默限流」还是「链路/代理断了」，在**同一个网络里**另开一个终端
`curl -m 10 -o /dev/null -w '%{http_code} %{time_starttransfer}\n' https://www.baidu.com`：
只有喜马拉雅超时就是被限（换出口或等几小时），全都超时就是链路（检查容器出网、代理）。

**某些集下不动，一直「会员专享」？**
付费集的音质需要真实设备指纹签名，服务端只返回账号有权限的档位。这些集会记成
`forbidden`，不影响其它集，也不会被反复重试。

**有的集一直下不来，日志写 `HTTP 403 下载失败`？**

付费集的 AAC 地址在 `audiopay` CDN 上，它**对每一条地址单独鉴权**。403 是「这条
地址被拒」，不是「这一集没有」。日志现在会带上 CDN 自己的说法（`X-TENGINE-ERROR`）：

| CDN 说什么 | 意思 | 该怎么办 |
|---|---|---|
| `auth failed - expired` | 地址过期 | 下一轮会自动重取一条新地址，不用管 |
| `auth failed - missing ... arg` | 地址被截断/拼接错 | 这是 bug，把整行日志贴出来 |
| `auth failed - invalid ...` | 签名对不上（UA/指纹与取地址时不一致） | 试 `[net] impersonate = ""` 关掉指纹跑一集对比 |

这类失败**不计入重试次数**：地址问题跟「这一集下不下来」是两件事，烧掉次数会让
这一集被永久跳过——那正是「一个大专辑中间少了几集、怎么点开始都补不回来」的来源。

**日志说「尺寸异常（9356812 vs 12524344），丢弃」，重试也下不来？**

这是**接口报的尺寸**和实际文件不符，不是文件残缺。怎么区分两者：

- 服务端给了 `Content-Length`：落地字节和它对得上 → 文件是完整的，日志改成
  「接口报 12.5 MB、实际 9.4 MB（-25%），文件完整，按实际入库」，**照常入库**。
  差同一个比例通常意味着「申请 256k、账号只给 192k」，接口报的 `downloadAacSize`
  还是按 256k 算的。这档照样能听，只是码率低于标称。
- 落地字节比 `Content-Length` 少 → 真断流，报「下载中断（已收 A / B，还差 C）：…；
  断点已保留，下一轮接着下」。
- 完全判不出总长（分块传输）且接口说差很多 → 仍然丢弃；这种情况**不扣重试次数**，
  下一轮还会再试，不会三轮之后被永久跳过。

**日志说「下载中断（已收 8.0 MB / 10.0 MB，还差 2.0 MB）：对端提前关闭了连接」？**

这是**连接被按体积掐断**，不是文件坏了，也不是通道挂了。判据很明确：断点是个整数
（`8388608` = 正好 8 MiB），而文件比它大——2026-12 实测客户端下载接口就是这样，每条
连接只给 8 MiB 就关。带上 `Range` 换一条连接接着要，剩下的就能拿完。

这种情况现在会在**同一轮里自动续传**（日志里出现 `[续传] 8.0 MB/10.0 MB，第 1 次从
断点接着下`），不需要等下一轮，也**不扣重试次数**。以前的续传只发生在下一轮，于是每轮
都记一次失败，三轮后撞满 `MAX_TRIES` 被永久跳过——「重试也下不下来」就是这么来的。

续传有两道护栏：连续两次一个字节都没多出来（对端不认 `Range`、每次都从 0 重来）就停手，
报「对端可能不认断点」；单个文件最多 24 条连接（≈192 MiB）。`.part` 无论成败都留着，
下一轮从断点接着下。

落地文件不到接口报的 50% 也不收：降一档码率正好是 50%，再低只能是试听片段。

**怎么找出到底少了哪几集？**

```bash
stillstream gaps 1912          # 这一张：缺哪几集、为什么缺
stillstream gaps               # 所有任务：哪些有缺口
stillstream gaps 1912 --json   # 交给脚本对账
stillstream gaps 1912 --repair # 「标记完成但文件不在」的集退回队列
```

它做的是三方对账：章节清单（应有）× 每集状态（以为）× 磁盘上的文件（实际）。
所以既能抓到 `failed`/`forbidden`，也能抓到「标记完成但文件已经被删/移走」。

两类缺口的补法不一样：

- **失败/无权限**：`stillstream resume 1912 --requeue` 把失败集整批放回队列（清零重试次数）；
- **ghost（文件被删/移走/换了硬盘）**：`gaps 1912 --repair` **只**把这几集放回队列。
  不能用 `requeue` 代替——那是按状态批量放回，同一张专辑里几千集好端端躺着，
  全放回等于重下整张。

**一直报「系统繁忙 ret=1001」、风控停不下来？**

`ret=1001` 是平台侧的反滥用响应，跟这一集的链接没关系。程序会按「冷却 60~75
分钟 → 连续 3 次熔断 → 停手 4 小时（再熔断翻倍，封顶一天）」退避，闸门期间一个
请求都不发。

**先分清是哪一层**，不同层处置完全不同：

1. **风控按通道算，不按账号算**。典型症状：同一个账号，手机 App 能播、官方 PC
   客户端能播，但**浏览器打开任何一集都是 `ret=1001`**。这说明账号和权限都没问题，
   被限的是网页/PC 播放域。程序现在的付费集链路是「客户端下载接口
   （`mobile.ximalaya.com`，与 App 同策略域）→ baseInfo（网页域兜底）→ 权限探针」，
   日志里 `[通道] 取地址改走 …` 会告诉你实际走的哪条。
2. **换出口 IP 试一次**：手机热点给电脑，浏览器再播同一集。能播 = IP 被打标，
   换 IP 或等它过期；还是 1001 = 账号会话层面的标记，浏览器彻底退出重登，
   用**新的整组 Cookie** 覆盖配置。
3. **`device_info` 用真实浏览器采集的**：内置模板是所有人共用的一份，等于把
   「同一台设备」摆到成千上万个 IP 上。按
   [「设备指纹：采一份自己的」](#设备指纹采一份自己的) 采一份。它救的是「签名
   签不出来」，救不了播放接口的 1001——两件事别混。
4. 换过以上任意一项后点一次「开始下载」，会清掉闸门立刻重试。

查的时候别反复点「开始下载」：每次都会清零闸门，等于把等待时间重来一遍，
标记只会越积越重。单集快速验证用 `stillstream probe <trackId>`，它只发一两个
请求，`[error]` 行会带上完整的 `ret` 和平台原话。

**日志报「签名不可用 / 设备指纹上报失败」？**

付费集要一次 `xm-sign`，签名靠上报设备指纹到 `hdaa.shuzilm.cn`（第三方反作弊
端点，不是喜马拉雅接口）。这条链路断了就下不了付费集，`RemoteDisconnected`、
`Connection aborted` 都是它被掐断的典型症状。程序现在会重试 3 次并复用连接，
仍然失败时按这个顺序查：

1. **这台机器能不能访问 `hdaa.shuzilm.cn`**：代理、防火墙、DNS 都可能拦。
   用 `stillstream doctor --sign --sign-times 5` 连测 5 次——只测一次容易骗人，
   这条链路是偶发被掐，平时一次就能过；
2. **有没有装 `curl_cffi`**：`doctor` 里的「签名通道 / 传输指纹」两行会写明。
   没装时握手是 requests 的指纹，而 UA 是 Chrome，对端最容易直接断连——
   `pip install "still-stream[tls]"` 或重建镜像即可；
3. 上面两条都正常还失败，多半是端点改版，把 `doctor --sign` 的完整报错留下来。

**推送配置了却收不到风控消息？**

先看日志里有没有 `[warn] 推送未启用`——`[notify] enabled = true` 和 `url` 两项
必须都有值，缺一个整条链路就是静默的。配置好后用设置页的「发送测试」验一次。
风控推送有节流：一张专辑里只推第一条命中 + 拉闸那条，不会一晚上推几百条。

**某些集明明没下过，却显示「累计失败 3 次，已暂停」？**

旧版本命中风控时会消耗单集的重试次数（现在不会了）。启动时会自动修复这类记录
（日志里是「修复 N 集：风控误伤的重试次数已归零」），也可以 `stillstream resume`。

**下下来的是 `.m4a` 还是 `.mp3`？**
按服务端给的真实容器走：MP4 存 `.m4a`，MP3 存 `.mp3`。想知道某集能给到哪一档，
用 `stillstream probe <trackId>`；`fetch --dry-run` 只列地址不下载。

**容器里要装 ffmpeg 吗？**
不用。标签和封面用 `mutagen` 写，纯 Python。镜像里也没有 ffmpeg。

**Windows 上双击 `.cmd` 闪退？**
先在 PowerShell 里跑 `python -m stillstream web` 看报错。多数是没 `pip install -e .`
或者 PATH 里的 Python 不是装依赖的那个。

**数据在哪？换机器怎么搬？**
`data_dir`（默认 `~/.still-stream`，容器里 `/data`）下的 `tasks.db` 就是全部状态，
连同媒体库一起拷到新机器、指好 `[paths]` 即可，已完成的不会重下。

---

## 项目结构

```
still-stream/
├── src/stillstream/
│   ├── cli.py           命令行入口（16 个子命令）
│   ├── config.py        配置加载 + 环境变量兼容层
│   ├── pipeline.py      CLI / Web 共用的编排（heal_jobs / run_targets / finish_job）
│   ├── runner.py        专辑循环、限速、风控熔断、TrackBudget（只下集，不写任务状态）
│   ├── store.py         任务库（SQLite 状态机）
│   ├── archive.py       标签、封面、后缀纠正
│   ├── naming.py        书名/作者/演播解析、位宽、路径截断
│   ├── ratelimit.py     三层闸
│   ├── notify.py        Webhook 模板推送
│   ├── adapters/        PC 通道、签名、解密、曲目列表
│   ├── domain/          模型与选质
│   └── web/             Web 控制台
│       ├── api.py       路由、参数校验、落库与网络请求
│       ├── view.py      前端 JSON 形状（纯函数，无 IO）
│       ├── worker.py    单个下载线程 + 状态快照
│       ├── server.py    内置 HTTP 服务
│       ├── ui.html     页面骨架
│       ├── ui.js       装配入口（import 下面几个模块）
│       └── ui/         core / jobs / settings / logs / board
├── docker/              Dockerfile、entrypoint、smoke.sh（起容器冒烟）、push.sh、hub-push.py
├── site/                官网（index / install / usage，纯静态，无构建步骤）
├── tools/               set-version.py（一处改版本）、check-site.py（官网自检）、诊断脚本
├── .github/workflows/   ci / docker-publish / site-deploy / hub-description
├── docs/                设计规格（设计-静流.md）、控制台截图
├── tests/               292 条测试（含真实录音样本的标识向量）
└── config.example.toml  配置模板```

---

## 开发

```bash
python -m pytest -q                    # 292 passed
python -m compileall -q src
python tools/set-version.py --check    # 五处版本号是否同一个值
python tools/check-site.py             # 官网自检：死链、根绝对路径、.nojekyll
bash docker/wsl-test.sh                # WSL/Linux 里构建镜像并冒烟（--down 关闭）
```

前端是三个静态文件，**改完要重启进程**：启动时一次性读进内存，不读盘。

### 发布（打标签即发版）

四条流水线各管一件事，红起来的原因不同，看名字就知道该修哪儿：

| workflow | 触发 | 做什么 |
|---|---|---|
| `ci.yml` | PR / push `main` | 版本口径、官网自检、单测矩阵（3.11 + 3.12）、镜像构建 + 起容器冒烟 |
| `docker-publish.yml` | 打 `v*` 标签 | 三道闸 → 构建 amd64+arm64 → 推 `latest` / 版本 / 次版本 |
| `site-deploy.yml` | `site/**` 变更 | 把 `site/` 那棵树推到 `gh-pages`（内容没变就跳过） |
| `hub-description.yml` | `README.md` 变更 | 把 README 渲染后同步到 Docker Hub 仓库页 |

发一个版本就三步：

```bash
python tools/set-version.py 0.2.6     # 七处一起改，改完会把下面两条命令打出来
git commit -am "发版 0.2.6" && git push
git tag v0.2.6 && git push origin v0.2.6
```

**版本闸**是这套流程的核心：tag 说的版本、`pyproject.toml`、`__version__`、
compose 钉的镜像 tag、官网三页的版本徽章、README 那句「另有 `0.2.14` / `0.2` 版本 tag」必须是同一个值，
任何一个对不上就在构建之前失败——一个字节都推不出去。因为**推送不可逆**：
被人拉走的那份 manifest 永远错着，而「回滚到 0.2.5」的前提是 `0.2.5` 指的一直是同一份镜像。

Docker Hub 上只出 `X.Y.Z` / `X.Y` / `latest` 三个标签（同 digest），不出 `main`、也不出
`sha-<短>`：每次合并都要移动的浮动标签换不来什么，而版本标签必须是不可变的。

流水线要在仓库里配一次（Settings → Secrets and variables → Actions）：

- `DOCKERHUB_USERNAME` / `DOCKERHUB_TOKEN`（access token，不是登录密码；需要 Read+Write+Delete）
- 官网第一次发布后要在 Settings → Pages 里把源选成 `gh-pages` 分支。没开之前
  `site-deploy` 只把分支推出来，站点地址还打不开——workflow 日志最后一步会把开通命令打出来。

**应急/离线发版**仍然可以用本地脚本，它跟流水线走同一份 Dockerfile 与 `docker/smoke.sh`：

```bash
bash docker/push.sh                 # 构建 → 冒烟 → 打 tag → 推送 → 同步仓库页
bash docker/push.sh --no-push       # 只本地构建，先自己验
bash docker/push.sh --no-hub        # 只推镜像，不动仓库页文案
bash docker/push.sh --multiarch     # 额外出 amd64+arm64 清单
```

**仓库页文案也是发版的一部分**：`docker/hub-push.py` 把 `README.md` 和
`docker/hub-short.txt`（一行短描述）同步到 Docker Hub 的仓库页。相对链接在推送时替换成
GitHub 绝对地址——Hub 不解析 `docs/console.png` 这种路径；短描述按 **UTF-8 字节**压到
100 以内（Hub 的校验算字节，中文一个字顶三个）。所以**改 README 就等于改 Hub 页**：

```bash
python docker/hub-push.py --dry-run   # 只渲染，看有多少相对链接没换掉
python docker/hub-push.py             # 单独同步，不重新构建镜像
```

镜像里的版本与提交写进了 OCI label，`docker inspect` 能看到：

```bash
docker inspect iamplusdev/still-stream:0.2.14 \
  --format '{{index .Config.Labels "org.opencontainers.image.version"}}'
```

`--multiarch` 有个坑：arm64 走 QEMU 模拟，`pip install curl_cffi` 没有预编译轮子会转源码编译，
慢十几分钟还可能失败。真发 arm64 就用 `WITH_TLS=0 bash docker/push.sh --multiarch`——
退回 `requests`，功能不受影响，只是少了真实 TLS 指纹。

### 官网

`site/` 是一份纯静态站点（没有构建步骤，双击 `index.html` 就能看）。改完推 `main`，
`site-deploy.yml` 会把 `site/` 的树原样搬到 `gh-pages`；内容与现有那份逐字节相同时直接跳过，
不会产生空提交。本机预览：

```bash
python -m http.server 8900 --directory site   # 然后开 http://127.0.0.1:8900/
python tools/check-site.py                     # 发布前先跑一遍死链检查
```

---

## 从 `xmd-archive` 升级

改名只改了展示层，**正在用的数据不会丢**：

| 旧 | 新 | 兼容方式 |
|---|---|---|
| 命令 `xmd` | `stillstream` | 两个入口都装着，`xmd` 保留 |
| 配置目录 `~/.xmd-archive` | `~/.still-stream` | 老目录存在就继续用它 |
| `XMD_*` 环境变量 | `STILLSTREAM_*` | 新名优先，旧名回落 |
| 头 `X-Xmd-Token` | `X-Stillstream-Token` | 两个都认 |
| 镜像 `xmd-archive` | `still-stream` | 重建镜像即可 |

浏览器里存的登录口令与主题偏好也会自动从旧键迁过来。

包本身换了名字，所以**装过旧版的话要重装一次**（配置与任务库不受影响）：

```bash
python -m pip uninstall -y xmd-archive
python -m pip install -e .
```

Docker 侧同理：`docker compose build --no-cache && docker compose up -d`，
旧容器 `xmd-archive` 可以 `docker rm -f` 掉。

---

## 合规与免责

- 只下载**自己账号有权限**的内容，仅限个人离线收听；
- 不绕过付费墙、不再分发、不商用；
- 限速不是「技术手段」，是基本的体面——对方服务器和你的账号都受益；
- 接口与签名随时可能变，本项目不保证长期可用；失效时请以 `doctor` 输出为准排查。
