# 喜马拉雅 VIP 音频批量归档方案（历史调研）

> **历史文档，不是当前技术方案。** 这是 2026-12-06 的立项调研，推荐「薄封装现成 Node 工具」。
> 实际实现走的是自研纯 Python 管线（见 [ARCHITECTURE.md](ARCHITECTURE.md)），
> 本文保留只为交代当时的判断依据与风险清单。

> 目标：用已开通 VIP 的账号，把专辑/有声书**缓慢、无人值守**地下载到服务器，产出**文件名与专辑目录一致、带完整标签和封面**的音频，供 Audiobookshelf / Ting Reader 等播放器直接刮削。
>
> 版本：v1（2026-12-06）｜适用：个人自用、单账号、非商业

---

## 0. 结论先行

1. **有现成工具，但没有"完全对口"的一体化工具。**
   最成熟的 [844704781/ximalaya_downloader](https://github.com/844704781/ximalaya_downloader)（Node，869★，2026-09 仍在修复）已经把最难的三件事做完了：扫码/Cookie 登录、整专辑批量下载、VIP 付费音频解密。它的慢速模式天然符合你"不怕慢、怕风控"的诉求。
2. **但它不满足你的第 5 条需求。** 它输出的是 `专辑名/1.标题.mp3`——没有补零、没有作者目录、**不写 ID3 标签、不带封面**，刮削基本命中不了。
3. **因此推荐路线是"薄封装"而不是"重写"**：现成引擎负责下载解密，你自己写一层**编排 + 归档后处理**（改名、转封装、写标签、贴封面）。工作量从"2~4 周从零开发"降到"1~2 天"。
4. **第 4 条需求（解密转码）大概率用不上。** 详见 §1.2。

---

## 1. 需求拆解与两个关键判断

### 1.1 你的 5 条需求 → 技术含义

| # | 你的原话 | 技术含义 | 难度 |
|---|---|---|---|
| 1 | 官方 App/PC 客户端需要反复手点、会卡住 | 需要**队列 + 断点续传 + 失败重试**，把"点"变成"挂着" | 中 |
| 2 | 登录已有权限账号，下载专辑 | Cookie/扫码登录 + 专辑章节列表 + 逐条取流 | **高**（签名与风控） |
| 3 | 不追求速度，可部署服务器慢慢下，避免风控 | **限速器 + 配额 + 退避**，比并发能力重要 | 低~中 |
| 4 | 需要解码软件对加密文件转 mp3 | 只有走"官方客户端下载"路线才需要 | **可绕过** |
| 5 | 文件名与专辑目录一致，便于刮削 | **命名规范 + ID3 标签 + 封面** | 低（但最容易被忽略） |

真正的工程风险集中在 #2：喜马拉雅的播放地址接口有 `xm-sign` 签名 + 设备指纹风控。这部分**不要自己从零逆向**，直接复用开源实现。

### 1.2 关键判断一：不需要"解密 .xm"这一步（走接口路线时）

两条技术路线的产物完全不同：

| 路线 | 拿到的东西 | 是否需要解密 |
|---|---|---|
| **官方 PC/App 客户端下载** | `.x3m` / `.xm` 加密容器（ID3 头里塞了 `TSIZ`/`TSRC`/`TENC` 等解密参数，仅首个 chunk 被 AES-256-CBC 加密） | **需要**：解密工具 → 再 ffmpeg 转码 |
| **接口直取播放地址**（开源工具走的路） | 服务端直接吐**已解密的音频流**（AAC/m4a 或 mp3） | **不需要**，也没有中间文件 |

844704781 的实现是：用带签名的接口拿到 `playUrlList[].url`，这个字段本身是 AES 加密的地址串，用内置的 `www2-decrypt.js` / `mac-decrypt.js` 在**内存里解出真实 URL**，然后直接 HTTP 下载音频字节流。

所以：**你不需要一个"解码软件"环节，也不需要"先下载 .xm 再转码"**。音频一落地就是可播放文件。

> 什么情况下才需要解密工具？只有你想处理**以前用官方客户端已经下载到本地的 .x3m 文件**。这时用
> [Ximalaya-XM-Decrypt](https://github.com/Diaoxiaozhang/Ximalaya-XM-Decrypt)（Python + WASM，三阶段解密，保留 ID3）或 [纯 Python 复刻版 gist](https://gist.github.com/chubei/c0ecb46b8e1cd1d6f60028cc55dee4f3)。这部分本方案列为"可选 M4"。

### 1.3 关键判断二：真正的难点是"归档质量"，不是"下载"

下载本身开源工具已解决。你的第 5 条需求（刮削）在中文有声书场景下失败率高，原因是：

- 文件名 `1.第一章.mp3` → 播放器按字符串排序得到 1, 10, 11, 2…，章节顺序全乱；
- 没有 `TALB`/`TPE1`/`TRCK` 标签 → 刮削引擎只能靠文件名猜，命中率极低；
- 目录层级是 `专辑名/` 而不是 `作者/专辑名/` → 缺少一级上下文约束，容易误匹配。

这才是需要你自己写代码的地方，也是本方案的价值所在。

---

## 2. 现成开源工具横评

### 2.1 下载类

| 项目 | 语言/形态 | 活跃度 | VIP 支持 | 整专辑 | 断点续传 | 命名/标签 | 服务端友好 |
|---|---|---|---|---|---|---|---|
| **[844704781/ximalaya_downloader](https://github.com/844704781/ximalaya_downloader)** | Node CLI | 869★，2026-09 修复"恢复可用" | ✅ 需浏览器真实指纹 | ✅ | ✅ 本地 DB 记录已下 path，重跑即增量 | ❌ `1.标题.ext`，无标签无封面 | ✅ 可 Cookie 模式免扫码 |
| **[aLIEz233/Ximalaya-Downloader-Next](https://github.com/aLIEz233/Ximalaya-Downloader-Next)** | Python + WebUI | 0★，WIP（2026-06 起） | ✅ 纯 Python 本地算 `xm-sign` | ✅ | ✅ `.part` + HTTP Range + SQLite 任务恢复 | 部分：序号补零，**无 ID3** | ⚠️ 登录依赖本机 Chrome Profile |
| [MuyuQ/ximalaya-downloader](https://github.com/MuyuQ/ximalaya-downloader) | Node CLI | 一般 | ✅ | ✅ | ✅ 跳过已存在 | 序号前缀 | ✅ |
| [Pixel457/ximalayadownloader](https://github.com/Pixel457/ximalayadownloader) | Chrome 扩展 | 一般 | ✅（需登录） | ✅ | ❌ | ❌ 浏览器逐个保存 | ❌ 不适合服务器 |

要点对比：

- **844704781**：双通道（web + PC 客户端）自动切换，一个通道被限就换另一个；`-s` 慢速模式 = 并发 1 + 每批随机 sleep 0.5–5s。这是目前**最稳、最像"挂着慢慢下"**的选择。
- **Next 版**：架构最干净（领域层/适配器/SQLite 任务库/风控报告/WebUI），命名已有 `001 标题` 补零逻辑，但**0 star、明确标注 WIP**，且默认链路依赖一个"设备上报服务"取 `cadd`/`sid`，长期可用性未知。适合当**参考实现**，不建议当生产依赖。
- **Chrome 扩展类**：本质是"帮你少点几下"，仍然是一个个文件弹下载框，不解决你的核心痛点。

### 2.2 解密类（仅处理已下载的 .x3m/.xm 时才需要）

| 项目 | 说明 |
|---|---|
| [Diaoxiaozhang/Ximalaya-XM-Decrypt](https://github.com/Diaoxiaozhang/Ximalaya-XM-Decrypt) | Python + 预编译 wasm，三阶段：AES-256-CBC → wasm `xmDecrypt` → base64 组合；保留 ID3，能输出 mp3/m4a/flac |
| [chubei gist](https://gist.github.com/chubei/c0ecb46b8e1cd1d6f60028cc55dee4f3) | 纯 Python 复刻，无 wasm 依赖 |
| [逆向分析原文](https://www.aynakeya.com/articles/ctf/xi-ma-la-ya-xm-wen-jian-jie-mi-ni-xiang-fen-xi) | 原理必读：只有第一个 chunk 被加密，密钥硬编码 `ximalayaximalayaximalayaximalaya` |

### 2.3 归档/刮削类（消费端）

| 方案 | 适配点 |
|---|---|
| **Audiobookshelf** | 目录 `作者/书名/`，靠 ID3 + 文件夹名解析；有声书体验最完整（进度同步、章节、倍速） |
| **Ting Reader（听悦）** | Rust 后端极省资源，**官方有 `ximalaya scraper` WASM 插件，直接从喜马拉雅抓元数据和封面** —— 对中文有声书命中率比 Audible 系高得多 |
| Emby / Jellyfin | 支持 `Author/Book Name/1- Chapter 1.mp3`，但中文有声书刮削弱 |

**建议**：下载端和服务端解耦。你只需要产出"规范的目录 + 标签"，Audiobookshelf 或 Ting Reader 都能吃；后者还能反过来用喜马拉雅自己的元数据补全。

---

## 3. 三条路线，按投入排序

### 路线 A：纯现成工具 + 手动整理（半天）

```
node xmd.js -a <albumId> -s -o D:/Audio/_staging
```
跑完手动用 Mp3tag 批量改标签、批量重命名。

- ✅ 今天就能用，零开发
- ❌ 每张专辑都要手动整理，20 张专辑就废了；标签靠手填不可持续
- 适合：**先验证可行性**，不作为长期方案

### 路线 B：现成引擎 + 自写归档层（推荐，1~2 天）★

保留 844704781 作为"下载引擎"（不 fork、不改它的解密代码），外面套一层 Python 服务：

```
[任务队列] → [调用 xmd.js 慢速下载] → [staging 目录] → [归档流水线] → [媒体库目录]
                                                          ↓
                                            ffprobe 判真实格式 → remux/转码
                                            → 规范命名 → 写 ID3 + 封面
```

- ✅ 人力成本 1~2 天；上游解密逻辑失效时，只需替换 engine 适配器
- ✅ 完全满足 5 条需求
- ❌ 依赖 Node 子进程（可接受：一起装在同一个容器里）

### 路线 C：自建全流程（2~4 周）

自己实现 `xm-sign` 生成、设备指纹、解密、任务引擎、WebUI。**不推荐**——你在跟一个持续对抗的风控系统赛跑，而这部分开源社区已经有人免费在跟。

> **决策建议：先做路线 A 验证（半天内确认 VIP 章节能下），确认后做路线 B。**

---

## 4. 路线 B 详细设计

### 4.1 架构

```
┌─────────────────────────────────────────────────────────────┐
│  Web UI / CLI（FastAPI，可选）                                │
│  添加专辑 → 看队列进度 → 手动重试 → 看风控事件                 │
└───────────────┬─────────────────────────────────────────────┘
                │
┌───────────────▼──────────────┐   ┌──────────────────────────┐
│  Orchestrator（Python）       │   │  SQLite                   │
│  - 专辑/章节目录同步          │◄─►│  albums / tracks / tasks  │
│  - 配额令牌桶 + 整点重置       │   │  risk_events / settings   │
│  - 指数退避 + 风控熔断         │   └──────────────────────────┘
└───────────────┬──────────────┘
                │ subprocess
┌───────────────▼──────────────┐
│  Engine Adapter               │
│  A: node xmd.js -s -a <id>    │  ← 默认：复用 844704781
│  B: xdl album <id>            │  ← 备选：复用 Next 版
└───────────────┬──────────────┘
                │ 落盘到 staging/<albumId>/
┌───────────────▼──────────────┐
│  Archive Pipeline             │
│  1 ffprobe 判真实容器/编码     │
│  2 remux(-c copy) 或转码       │
│  3 命名规范化                  │
│  4 mutagen 写 ID3 + 嵌封面     │
│  5 生成 cover.jpg / metadata   │
└───────────────┬──────────────┘
                │
        /library/[作者]/[专辑]/01 - 章节.m4a
                │
        Audiobookshelf / Ting Reader 扫描刮削
```

### 4.2 模块职责

| 模块 | 输入 | 输出 | 关键点 |
|---|---|---|---|
| Catalog | albumId | 专辑名、作者/主播、封面 URL、章节列表（含序号与标题） | 章节列表走 `mobile.ximalaya.com/mobile/v1/album/track`，**无需签名**，便宜 |
| Orchestrator | 专辑任务 | 调度决策 | 同一时刻只跑一个下载进程；每账号小时配额 |
| Engine Adapter | albumId + staging 路径 | 原始音频文件 | 只做 `subprocess` 调用 + 解析日志，不改上游代码 |
| Archive Pipeline | staging 文件 | 规范文件 + 标签 | 幂等：已归档的跳过，可反复重跑 |
| Risk Guard | 失败类型 | 暂停/退避/熔断 | 区分"网络错"和"风控错"，两者处理完全不同 |

**Engine Adapter 接口建议**（为将来换引擎留口）：

```python
class Engine(Protocol):
    def download_album(self, album_id: str, staging: Path, slow: bool) -> EngineResult: ...
    # EngineResult: ok / partial / rate_limited / forbidden / unavailable
```

### 4.3 数据表

```sql
albums(album_id PK, title, author, narrator, cover_url, total, finished, category, created_at)
tracks(album_id, track_id PK, idx, title, duration, vip_only, state, src_path, out_path, retries)
tasks(album_id, state, priority, attempts, next_run_at, last_error, updated_at)
risk_events(ts, kind, album_id, track_id, http_code, note)   -- 不存 cookie / URL
```

`state` 状态机：`pending → fetching → staging → archiving → done`，异常分支 `rate_limited / forbidden / unavailable / failed`。

### 4.4 风控策略（这是"不怕慢"的具体实现）

据上游 README 与实测结论（2024 记录，2026 仍在维护）：

- 单账号约 **400 条/小时**；被限后**整点重置**；
- web 通道有**日额度**，超额提示"今天操作太频繁"；
- 部分专辑（恐怖/悬疑类）在**客户端渠道被限制**（`ret=924`），与程序无关；
- 付费/VIP 播放接口需要**真实浏览器的设备指纹**生成 `xm-sign`；无头/自动化浏览器（Selenium/Playwright）采出来的指纹**会被直接拒绝**。

落地参数建议：

| 项 | 建议值 | 理由 |
|---|---|---|
| 并发 | **1**（强制） | 上游 `-s` 已是并发 1；任何并发提升都会放大风控概率 |
| 速率 | 每曲间隔 3~8s 随机抖动 | 别用固定间隔，固定间隔最容易被识别 |
| 小时配额 | 250~300 | 留 25% 余量；400 是理论上限不是安全线 |
| 日配额 | ≤ 2000 曲 | 避开 web 日额度 |
| 触发限流 | 暂停当前账号 **60~75 分钟**，跨整点再续 | 整点重置是官方机制 |
| 连续 3 次风控 | 熔断当晚，次日再跑 | 避免账号被标记 `isRobot` |
| 运行时段 | 夜间 00:30–07:00 为主 | 与真人使用习惯错开，降低异常评分 |
| 探测 | 下载 1 曲后校验 `isRobot`/`vip` 状态 | 上游 `_checkUser` 已返回该字段，直接读日志 |

> **务必**：先用 5~10 曲的小专辑试跑一轮，确认没有 `isRobot` 告警，再上大专辑。VIP 主账号被封的代价远大于开发成本。

### 4.5 命名与标签规范（对应需求 5）

**目录结构**（Audiobookshelf / Emby 都能识别，且留了作者级上下文）：

```
/library/
  刘慈欣/                               ← 作者或主播（TPE1）
    三体（全六季）/                      ← 专辑名（TALB）
      01 - 第1集 科学边界.m4a
      02 - 第2集 射手与农场主.m4a
      ...
      cover.jpg                        ← 专辑封面（Primary 图）
      metadata.json                    ← 可选：简介、来源 URL、章节映射
```

**为什么这样命名**：
- `01` 补零到与总集数同宽（100 集就 `001`），保证任意播放器按字符串排序都正确；
- ` - ` 分隔符是 Audiobookshelf / Emby 的官方推荐格式，能被解析出章节号；
- 文件名里**不要**保留"第01集"以外的花活（`【VIP】`、`完整版`、emoji），否则刮削会被干扰。

**ID3 标签映射**（用 `mutagen` 写，Audiobookshelf 优先读标签，标签缺失才退回文件名）：

| 标签 | 内容 | 说明 |
|---|---|---|
| `TIT2` / title | 章节标题（去掉序号） | 播放列表显示用 |
| `TALB` / album | 专辑名 | 同一专辑必须完全一致 |
| `TPE1` / artist | 作者或主播 | 刮削主要依据之一 |
| `TPE2` / albumartist | 同 `TPE1` | 多播者时统一为专辑名 |
| `TRCK` / tracknumber | `1/120` | **带总数**，播放器才能算进度百分比 |
| `TDRC` / date | 专辑年份 | 有则填 |
| `TCON` / genre | `有声书` / `评书` / `播客` | 便于分库 |
| `APIC` | 专辑封面 JPEG | 同时另存 `cover.jpg` |
| `COMM` | `source=https://www.ximalaya.com/album/<id>` | 便于回溯，不影响刮削 |

**可选增强**：如果目标播放器支持 `m4b`，可以把整专辑 remux 成**单文件带章节**的 m4b（`ffmpeg -f ffmetadata`），进度条按章节跳转体验最好。但多文件更通用，建议**先多文件，m4b 作为后处理可选**。

### 4.6 格式与转码策略

上游工具的扩展名来自 HTTP `Content-Type`，这里有个**真实的坑**：

```js
// 上游 getFileExtension 的实现
contentType.split('/')[1].replace("x-", "")
// audio/mpeg → ".mpeg"（不是 .mp3）
// audio/mp4  → ".mp4" （不是 .m4a）
```

所以落盘文件可能叫 `1.第1集.mpeg`。**归档层必须用 `ffprobe` 判真实容器和编码，而不是信扩展名**：

```bash
ffprobe -v error -select_streams a:0 \
  -show_entries stream=codec_name,codec_type -of default=nw=1:nk=1 input.mpeg
```

| 源编码 | 处理 | 理由 |
|---|---|---|
| AAC（`aac`） | `ffmpeg -i in -c:a copy out.m4a` | **无损 remux**，秒级完成，音质零损失 |
| MP3（`mp3`） | `-c:a copy out.mp3` | 同上 |
| 其他/异常 | 转码 `-c:a libmp3lame -b:a 192k` | 兜底 |

**不要默认转 mp3**：VIP 高清流多为 AAC，AAC→MP3 是有损二次编码。除非你的播放器不支持 m4a，否则保留 AAC。

---

## 5. 落地步骤与验收

| 阶段 | 内容 | 工时 | 验收标准 |
|---|---|---|---|
| **M0 可行性验证** | 本地跑 `xmd.js -a <小专辑> -s`；按 README 采集 `device-info.json`；确认 VIP 章节能下 | 0.5 天 | staging 里出现可播放文件；日志无"被风控"；`isRobot` 为否 |
| **M1 归档流水线** | ffprobe 判格式 + remux + 命名 + mutagen 标签 + 封面 | 1 天 | 3 张不同专辑跑完，Audiobookshelf/Ting Reader 扫描后书名、作者、章节数、封面全对 |
| **M2 编排与限速** | SQLite 任务库、配额令牌桶、退避熔断、断点续跑、Docker | 1~2 天 | 断网/杀进程后重启能续；连续跑 6 小时无风控告警 |
| **M3 无人值守** | 定时追更（每周增量）、Web 看板、失败告警 | 1~2 天 | 连载专辑自动补新集；失败可一键重试 |
| **M4 可选** | 历史 `.x3m` 文件解密归档；m4b 单文件带章节 | 按需 | 旧文件也能进库 |

**Docker 化建议**（M2）：一个镜像里同时装 Node 20（跑引擎）+ Python 3.11（跑编排）+ ffmpeg；`/staging` 与 `/library` 分两个卷，媒体库目录挂载给 Audiobookshelf。

**登录在无头服务器上的两个办法**：
1. 本地跑一次扫码，把 `~/.xmd/www2-cookies.json` 和 `~/.xmd/mac-cookies.json` 拷到服务器（工具就是从这两个路径读 Cookie，跳过扫码）；
2. 或改 `config.json` 的 `cookie.<type>.serverMode = true`，直接粘 Cookie 字符串（过期需手动更新）。

---

## 6. 已知坑清单（都是会真实踩到的）

1. **扩展名不可信**：`.mpeg` / `.mp4` / 无扩展名都可能出现，必须 ffprobe 判定。
2. **付费章节报"被风控"但其实是指纹问题**：必须用**日常在用的** Chrome/Edge 采集 `device-info.json`，指纹浏览器/自动化浏览器采的会被拒。
3. **`ret=924` 不是 bug**：该专辑在客户端渠道不可用（恐怖、悬疑类常见），换 web 通道或放弃。
4. **web 通道日额度 vs pc 通道小时额度**是两套限制，工具会自动切，但两边都限时只能等。
5. **扫码登录需要图形界面**：`_openQrCode` 用 `start`/`open`/`xdg-open`，纯无头服务器会失败（但二维码 PNG 仍会写到 `~/.xmd/`，可下载来看）。
6. **长专辑耗时线性增长**：300 集 × 平均 20 分钟 ≈ 100 小时音频，按 250 曲/小时算约 1.5~2 小时纯下载，但 3~8s 抖动下实际 3~4 小时；800 集以上建议分两晚。
7. **上游会失效**：喜马拉雅改风控，工具就会短暂不可用（仓库首页会写"恢复可用"）。所以**架构上必须把引擎做成可替换适配器**。
8. **同一专辑重跑是安全的**：上游用本地 DB 记录 `path`，已下载文件直接跳过——这让"每晚跑一次补新集"成为天然增量方案。

---

## 7. 合规边界

- 仅用于**已开通 VIP 权限的内容**，且仅限**个人离线收听**的合理使用；不要再分发、不上传到公开网盘、不做二次商业利用。
- 不做批量转售、不绕过付费墙（本方案所有请求都带你自己账号的登录态）。
- 控制速率不只是为了不被封号，也是**不给对方服务器添麻烦**——你"接受慢"这件事本身就是最好的合规姿势。
- 平台服务条款通常禁止自动化抓取，风险自担；建议**用备用账号先验证**，再上主 VIP 账号。

---

## 8. 参考链接

**下载引擎**
- https://github.com/844704781/ximalaya_downloader （主选，Node，869★）
- https://github.com/aLIEz233/Ximalaya-Downloader-Next （参考/备选，Python WebUI）
- https://github.com/MuyuQ/ximalaya-downloader （备选，Node CLI）

**解密（仅处理已下载 .x3m 时）**
- https://github.com/Diaoxiaozhang/Ximalaya-XM-Decrypt
- https://gist.github.com/chubei/c0ecb46b8e1cd1d6f60028cc55dee4f3
- https://www.aynakeya.com/articles/ctf/xi-ma-la-ya-xm-wen-jian-jie-mi-ni-xiang-fen-xi

**加密/签名原理**
- https://github.com/tsui603/ximalaya-audio

**归档与刮削**
- https://audiobookshelf.org/docs/documentation/libraries/book-library/directory-structure
- https://github.com/dqsq2e2/ting-reader （含 ximalaya scraper 插件）
- https://www.tingreader.cn/guide/faq （**目录命名规则官方说明，最新版以此为准**）
- https://support.emby.media/support/articles/Audio-Book-Naming.html

---

# 附录 A：Ting Reader 接入修订（v2，2026-12-06）

> 针对实测反馈的三个问题：① 慢速模式仍被风控 ② 音质与官方 PC/Android 不对应 ③ 不需要 web 通道。
> 结论：**①② 是上游实现缺陷，改 4 处代码（约 60 行）即可；③ 只要加 `-t pc` 就解决，零改动。**
> 另：§4.5 的"作者/专辑/"两层结构是给 Audiobookshelf 用的，**Ting Reader 的规则完全不同**，本附录 A.4 为修正版。

## A.1 三个问题的根因（都能在源码里指到行）

### 问题①：慢速模式根本不慢

`xmd.js` 慢速模式的实际逻辑：

```js
if (options.slow) {
  await sleep(Math.floor(Math.random() * (5000 - 500 + 1)) + 500)   // 0.5~5s
}
```

并发被锁成 1，但**每曲只等 0.5~5 秒，平均 2.75 秒 → 约 1300 曲/小时**。而上游 README 自己写的封控阈值是 **400 曲/小时**。

> 也就是说：`-s` 的设计目标是"温柔一点"，但它的节流强度只有安全线的 **1/3**。这就是"开了慢速还是被风控"的直接原因——不是玄学，是算术。

更糟的是：默认 `-t` 为空时**两个通道同时登录**，一次下载会同时消耗 web 和 pc 两条通道的配额，等于把两个限额都提前打满。

### 问题②：音质取错了，而且选质逻辑是死代码

`abstractDownloader.js` 里付费音频的选质函数：

```js
_playUrl = (t) => {
  let e, r = {}, n = 1;
  return r.mediaType && t.some(...),        // r 是空对象 → r.mediaType 永远 undefined → 这段是死代码
         e || (e = t[0].url),               // 于是永远取「数组第 0 个」
         n = t[0].qualityLevel,
         { qualityLevel: n, encodeText: e }
}
```

两处硬伤：

1. **永远取 `playUrlList[0]`**，不按码率排序。服务端返回顺序不等于音质高低，实测常常第 0 个就是最低档。
2. 请求时 **`trackQualityLevel=1` 写死**：
   ```js
   `.../mobile-playpage/track/v3/baseInfo/${Date.now()}?device=${this.playDeviceType}&trackId=${trackId}&trackQualityLevel=1`
   ```

而 `playUrlList[].type` 本身是**「编码_码率」**格式（如 `M4A_64` / `M4A_128` / `MP3_32` / `AAC_24`），信息是齐全的——上游拿到了却没解析，白白浪费。

对比一下做得对的实现（Next 版 `domain/models.py`）：

```python
def _type_score(t):            # 解析 "M4A_128" → (128, 2)
    parts = t.split("_")
    bitrate = int(parts[-1]) if parts[-1].isdigit() else 0
    codec_rank = {"M4A": 2, "AAC": 2, "MP3": 1}.get(parts[0].upper(), 0)
    return bitrate, codec_rank
# high → 排序后取第一个；standard → 取第二个；low → 取最后一个
```

### 问题③：web 通道本身就是负担

`-t` 不写时，`DownloaderFactory._login(null)` 会同时 push `WebSiteDownloader` 和 `DarwinDownloader`。web 通道除了音质最差，还额外要求 `wfp`（要调阿里 ats SDK 取 openid）、有**独立的日额度**、且失败后会自动降级到它——三个坏处叠一起。

**修法：显式 `-t pc`。** `_login('pc')` 只会 push `DarwinDownloader`，web 彻底消失，一行代码都不用改。

---

## A.2 最小补丁清单（推荐先走这条，1 天内见效）

### 补丁 1：调慢速模式的节流强度

`xmd.js`，把慢速分支的 sleep 区间改掉：

```js
if (options.slow) {
  const min = 9000, max = 16000           // 平均 12.5s/曲 ≈ 288 曲/小时
  await sleep(Math.floor(Math.random() * (max - min + 1)) + min)
}
```

配套加一个**小时配额闸**（放在 `while (true)` 循环顶部）：

```js
const HOUR_QUOTA = 250
let hourStart = Date.now(), hourDone = 0
// 循环内，每成功一曲 hourDone++；
// 若 hourDone >= HOUR_QUOTA：睡到下一个整点再继续
if (hourDone >= HOUR_QUOTA) {
  const waitMs = 3600000 - (Date.now() - hourStart) + 30000   // 跨整点再多等 30s
  log.warn(`本小时已达 ${HOUR_QUOTA} 曲配额，休眠 ${Math.round(waitMs / 60000)} 分钟后继续`)
  await sleep(waitMs)
  hourStart = Date.now(); hourDone = 0
}
```

> 为什么是 250：400 是**被判定限流**的线，不是安全线。留 35%~40% 余量，配合 12.5s 抖动，实际稳定在 250~288 曲/小时。

### 补丁 2：修选质逻辑

`handler/abstractDownloader.js`，整体替换 `_playUrl`：

```js
_playUrl = (t) => {
  const score = (type) => {
    const parts = String(type || '').split('_')
    const bitrate = Number(parts[parts.length - 1]) || 0
    const codec = { M4A: 2, AAC: 2, MP3: 1 }[String(parts[0] || '').toUpperCase()] || 0
    return [bitrate, codec]
  }
  const sorted = [...t].sort((a, b) => {
    const A = score(a.type), B = score(b.type)
    return B[0] - A[0] || B[1] - A[1]      // 码率优先，同码率 AAC 优先
  })
  const best = sorted[0]
  log.info(`可用音质: ${t.map(x => x.type).join(', ')} → 选中 ${best.type}`)
  return { qualityLevel: best.qualityLevel, encodeText: best.url, type: best.type }
}
```

这行 `log.info` 很关键：**它会把你每一集真实可用的音质档位打出来**，是后面标定的依据。

### 补丁 3：让 `trackQualityLevel` 可调

`handler/abstractDownloader.js` 的 `_getPaidPlayUrl`，把写死的 `1` 提出来（先写成常量，标定完再定）：

```js
const QUALITY_LEVEL = 2    // 0/1/2/3 待标定，见 A.3
const url = `${config.baseUrl}/mobile-playpage/track/v3/baseInfo/${Date.now()}?device=${this.playDeviceType}&trackId=${trackId}&trackQualityLevel=${QUALITY_LEVEL}`
```

### 补丁 4：PC 通道的设备标识对齐

`handler/darwinDownloader.js` 的 `_getCookies` 目前写死了 `1&_device = darwin&<uuid>&4.0.2`，而 `_getPaidCookies` 又写 `win32&<uuid>&4.0.14`。两处不一致会让"设备指纹 ↔ Cookie 设备"自相矛盾，是风控的加分项（减分项的反面）。

对齐成同一套（`win32` + 同一个 `pcDeviceId` + 同一个版本号）。纯 PC 场景下建议统一为：

```js
addCookie(cookies, '1&_device', `win32&${this.pcDeviceId}&4.0.14`)
```

### 为什么"打补丁"比"重写"划算

你要改的三件事——**只用 PC 通道、按码率选质、限速强度**——全部落在**编排层**（`xmd.js` + 一个选质函数），而编排层恰恰是最容易替换的部分。真正难的是 `xm-sign` 生成、设备指纹上报（`ats.2.5.7.js`）和 URL 解密（`mac-decrypt.js`），这些**一行都不用动**。

---

## A.3 音质标定实验（必做，参数语义官方无文档）

`trackQualityLevel` 到底 0/1/2/3 各对应什么档位，**没有任何公开文档**。唯一可靠的办法是实测：

1. 打上补丁 2 的 `log.info`；
2. 挑一个**你有权限的 VIP 单集**（记下 trackId）；
3. 把补丁 3 的 `QUALITY_LEVEL` 依次改成 `0 / 1 / 2 / 3`，每次跑：
   ```bash
   node xmd.js -a <albumId> -s -t pc --range 1-1
   ```
   （或用 1 集的临时专辑；重点是让日志打出 `可用音质: ...`）
4. 记录每次的 `type` 列表，例如：
   ```
   LEVEL=0 → M4A_24
   LEVEL=1 → M4A_64, MP3_64
   LEVEL=2 → M4A_128, M4A_64, MP3_64
   LEVEL=3 → M4A_256, M4A_128, ...
   ```
5. 用 `ffprobe` 验证落盘文件的真实码率，别只看文件名：
   ```bash
   ffprobe -v error -show_entries format=bit_rate,duration -of default=nw=1 1.xxx.m4a
   ```

**判读方法**：找到能返回 `M4A_128` 及以上的那个 level，就是你要写死的值。如果 `LEVEL=3` 也能出 `M4A_256`，说明超高音质对你账号开放（VIP 通常解锁超高/无损），直接用它。

> 注意：`device=win` 是 PC 客户端。如果你要和**安卓 App** 的音质对齐，把 `playDeviceType` 改成 `android` 再标一遍——两条链路的可用档位不一定相同，密文算法也不同（上游注释明确写了"付费声音接口按这个值决定密文用哪套算法加密"）。**建议只保留一条链路，不要混用**，否则音质和风控都不可控。

**为什么这一步不能省**：如果 `trackQualityLevel` 是"上限"而不是"精确档"，那补丁 2 的排序就是对的做法（无论返回几个，都挑最高）；如果它是"精确档"，那补丁 3 的常量就是决定因素。**两种情况的代码都写好，标定完只需改一个常量。**

---

## A.4 Ting Reader 的目录与标签规范（重要修正）

§4.5 写的 `作者/专辑/章节` 是 **Audiobookshelf/Emby 的规则**。Ting Reader 官方 FAQ 的规则完全不同，照 §4.5 建目录会被识别成一堆"系列"，刮削反而更差。

### 官方规则（2026-12 现行版本）

| 规则 | 说明 |
|---|---|
| 一本书 = 一个文件夹 | 文件夹名就是书名来源，**不要**再加作者父目录（会被当成"系列"） |
| 独立书籍命名 | `书名 - 人名`；只有一个人名时**默认当作者** |
| 两项都明确 | `书名 - 作者 / 演播`（斜线**必须用全角 ／**，半角是路径分隔符） |
| 竖线截断 | `书名 | 其他说明` —— **竖线后的营销文案会被自动忽略** |
| 系列 | 父目录放作者/演播，子目录按"第一部/S01"分部，会继承父目录信息并归入同一系列 |
| 章节过多 | 书文件夹下按 `1-50` / `51-100完结撒花` 建子目录，扫描时**合并为同一本书**，区间后文字忽略 |
| 章节排序 | `1.mp3 2.mp3 10.mp3` 按**数值**排序；也认 `第二章 xxx.mp3`、`第四百七十章 xxx.mp3` |
| 标题来源 | 文件/文件夹名可参与标题解析，优先级可调；会智能剥掉重复的书名/作者名 |

### 推荐产出结构

```
/app/storage/
  三体（全六季） - 刘慈欣 ／ 紫襟/          ← 竖线后营销词会被忽略，可原样保留
    001 科学边界.m4a
    002 射手与农场主.m4a
    ...
    cover.jpg
```

要点：

- **文件夹名直接用 `albumTitle - author ／ narrator`**。喜马拉雅专辑名常带 `| 精品广播剧，刘慈欣著` 这种尾巴，**不用手工清洗**——Ting Reader 会忽略竖线后的内容。这正好省掉了刮削前最烦的一步。
- **不要**按 `作者/专辑/` 分层（那会把作者当系列名）。
- 单部 >150 集时用 `001-150/` 分组，避免一次列出上千集。
- 音频**保留 m4a 原始编码，不要转 mp3**：Ting Reader 原生支持 MP3/M4A/M4B/FLAC/OGG/OPUS/WAV，转码纯属自损音质。
- 封面同时给两处：`cover.jpg` + ID3 `APIC`（Ting Reader 会从封面提取主色做主题色，没有封面体验差一截）。
- ID3 仍建议写全（TALB/TPE1/TRCK/TIT2），因为 Ting Reader 的"标题来源优先级"里含内嵌标签，标签和文件夹名一致时命中率最高。
- 扫描：存储库设置里把刮削源选 **ximalaya** 插件，首次做一次"完整扫描"；手动锁定的元数据后续扫描会保留。
- 挂载记得用 `:rw`（`/app/storage` 默认写入 NFO/metadata 需要写权限），`/app/storage` 是唯一需要暴露给下载端的目录。

### 归档流水线相对于 Ting Reader 的最小改动

原方案 §4.5 的 ID3 映射不用变，只改两处产出路径：

```python
book_dir = f"{album_title} - {author} ／ {narrator}"     # 全角 ／
track_name = f"{idx:03d} {title}.m4a"
```

---

## A.5 实施顺序（一天能跑通）

| 步 | 动作 | 预计 | 验收 |
|---|---|---|---|
| 1 | `npm install`，采集 `device-info.json`，本地扫码登录一次 | 20 min | `node xmd.js -a <小专辑> -t pc --range 1-3` 能下 3 集 |
| 2 | 打补丁 3（`QUALITY_LEVEL`）+ 补丁 2（`_playUrl` + 日志），做 A.3 标定 | 40 min | 确定 level 常量；日志能看到 `M4A_128` 之类 |
| 3 | 打补丁 1（sleep 9~16s + 250/h 闸），跑一张 100 集专辑 | 3~5 h | 全程零风控；日志里 `isRobot` 为否 |
| 4 | 归档层：ffprobe → 改名 → ID3 + 封面，落到 `/app/storage` | 2~3 h | Ting Reader 扫描后书名/作者/演播/章节数/封面全对 |
| 5 | 定时任务（每晚补新集）+ 失败重试 | 1 h | 连载专辑第二天自动多出新增集数 |

**风险提示**：第 3 步是唯一会真的消耗账号信用的环节。建议先用**非主号**跑 50 集验证，或者主号只跑夜间、单次不超过 250 集。风控触发后**不要反复重试**，等整点或次日。
