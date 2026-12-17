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

- [快速开始](#快速开始)（Docker / Windows / Linux / 第一次填 Cookie）
- [它怎么工作](#它怎么工作)（完整设计见 [ARCHITECTURE.md](docs/ARCHITECTURE.md)）
- [项目参考与致谢](#项目参考与致谢)
- [命令一览](#命令一览) · [命名与归档](#命名与归档) · [配置](#配置)
- [排障](#排障)（完整清单见 [FAQ.md](docs/FAQ.md)）
- [项目结构](#项目结构) · [开发](#开发) · [发布（打标签即发版）](#发布打标签即发版) · [官网](#官网)
- [从 `xmd-archive` 升级](#从-xmd-archive-升级) · [合规与免责](#合规与免责)

用户向文档以[官网](https://iamplusdev.github.io/still-stream/)为准：安装见「安装与部署」，操作见「使用说明」。

---

---

## 快速开始

### Docker（NAS / 服务器，最省事）

镜像已发布到 Docker Hub：[`iamplusdev/still-stream`](https://hub.docker.com/r/iamplusdev/still-stream)
（`latest` 跟主干，另有 `0.3.0` / `0.3` 版本 tag）。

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

compose 里钉的是**版本号**（`image: iamplusdev/still-stream:0.3.0`），不是 `latest`：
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

没有 Cookie 任何一集都取不到地址。四种填法：网页设置页粘贴（推荐）、PC 客户端免抓包读取、
配置文件、环境变量。完整步骤与 NAS 上传 `xima.db` 的做法见
[官网 · 安装 / Cookie](https://iamplusdev.github.io/still-stream/install.html#cookie)
或 [docs/COOKIE.md](docs/COOKIE.md)。

PC 上装了这套工具：`stillstream cookie` 直接把整串 Cookie 复制到剪贴板。
电脑上**只装了官方 PC 客户端**时，不用抓包也不用装 Python：PowerShell 里执行这一条即可。

```powershell
& ([scriptblock]::Create([Text.Encoding]::UTF8.GetString((iwr https://iamplusdev.github.io/still-stream/get-cookie.ps1 -UseBasicParsing).RawContentStream.ToArray()).TrimStart([char]0xFEFF)))
```

不联网就用仓库里的 [`tools/get-cookie.ps1`](tools/get-cookie.ps1) 整段贴进 PowerShell。
填完跑一次 `stillstream doctor`，四项全打勾再入队。

---

## 它怎么工作

静流把「取地址 → 下载 → 校验 → 写标签 → 归档」拆成可单独重试的五步，速度压在默认
300 集/小时：配额、9～16 秒随机间隔、风控冷却三层串联；盘快满时停在集边界，不扣重试次数。
状态落 SQLite，进程重启后接着下。

和常见下载器最大的差别在**归档层**：编号位宽跟着总集数走、清洗运营尾巴、写全标签与封面、
按真实容器选后缀，并且**先暂存、整本入库**——扫描器看到的是完整的一本书，不是夹着 `.part` 的残书。

设计权衡、数据流、限速器与前端拆分见 [ARCHITECTURE.md](docs/ARCHITECTURE.md)；
按时间追加的实现记录见 [设计-静流.md](docs/设计-静流.md)。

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

设备指纹的采集步骤见
[ARCHITECTURE.md · 设备指纹：采一份自己的](docs/ARCHITECTURE.md#设备指纹采一份自己的)。
完整配置项与逐项说明在 `config.example.toml` 的注释里。

---

## 排障

慢速、403、尺寸异常、缺集、1001、签名、推送等完整排查顺序见 [FAQ.md](docs/FAQ.md)。
这里只留一句：**先分清是通道、出口 IP、Cookie 还是签名**——别反复点「开始下载」，
每点一次都会清掉风控闸门，等于把等待时间重来一遍。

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
│       └── ui/         core / board / jobs / search / tracks / settings / logs
├── docker/              Dockerfile、entrypoint、smoke.sh（起容器冒烟）、push.sh、hub-push.py
├── site/                官网（index / install / usage / troubleshooting，纯静态）
├── tools/               set-version.py、check-site.py、check-docs.py、诊断脚本
├── .github/workflows/   ci / docker-publish / site-deploy / hub-description
├── docs/                ARCHITECTURE / FAQ / COOKIE / 设计日志
├── tests/               pytest 测试（含真实录音样本的标识向量）
└── config.example.toml  配置模板```

---

## 开发

```bash
python -m pytest -q                    # 发版前必须全绿（条数会随功能增长）
python -m compileall -q src
python tools/set-version.py --check    # 七处版本号是否同一个值
python tools/check-docs.py             # 文档/官网里的版本号、锚点、数字是否漂移
python tools/check-site.py             # 官网自检：死链、根绝对路径、.nojekyll
bash docker/wsl-test.sh                # WSL/Linux 里构建镜像并冒烟（--down 关闭）
```

前端是一个页面加 `web/ui/` 下的原生 ES module，**改完要重启进程**：启动时一次性读进内存，不读盘。

发版前除了改七处版本锚点，还要把 `site/assets/img/VERSION.txt` 更新成新版本并重拍官网截图；
`check-docs.py` 会拿这个文件当截图版本戳，没重拍就在 CI / 打 tag 时拦下来。

### 发布（打标签即发版）

四条流水线各管一件事，红起来的原因不同，看名字就知道该修哪儿：

| workflow | 触发 | 做什么 |
|---|---|---|
| `ci.yml` | PR / push `main` | 版本口径、文档事实自检、官网链接自检、单测矩阵（3.11 + 3.12）、镜像构建 + 起容器冒烟 |
| `docker-publish.yml` | 打 `v*` 标签 | 三道闸 → 构建 amd64+arm64 → 推 `latest` / 版本 / 次版本 |
| `site-deploy.yml` | `site/**` 变更 | 把 `site/` 那棵树推到 `gh-pages`（内容没变就跳过） |
| `hub-description.yml` | `README.md` 变更 | 把 README 渲染后同步到 Docker Hub 仓库页 |

发一个版本就三步（界面有变化时额外重拍截图、更新截图版本戳）：

```bash
python tools/set-version.py 0.2.6     # 七处一起改，改完会把下面两条命令打出来
git commit -am "发版 0.2.6" && git push
git tag v0.2.6 && git push origin v0.2.6
```

**版本闸**是这套流程的核心：tag 说的版本、`pyproject.toml`、`__version__`、
compose 钉的镜像 tag、官网三页的版本徽章、README 那句「另有 `0.3.0` / `0.3` 版本 tag」必须是同一个值，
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
docker inspect iamplusdev/still-stream:0.3.0 \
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
