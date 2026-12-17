# Cookie：从哪来、怎么填

> 没有 Cookie 任何一集都取不到地址。本文是 README 的展开页；官网完整图文步骤见
> [安装与部署 · 第一次：Cookie](https://iamplusdev.github.io/still-stream/install.html#cookie)。

## 四种填法

| 方式 | 怎么做 |
|---|---|
| 网页（推荐） | 控制台 → 设置 → 账号与网络 → 粘进 Cookie → 保存 |
| PC 客户端（免抓包） | Windows 本机控制台点「从本机 PC 客户端读取」；NAS / 远程部署点「导入 PC 客户端数据库…」，选 PC 上的 `%APPDATA%\Ximalaya SetUp\db\xima.db` |
| 配置文件 | `config.toml` 里 `[cookie] value = "…"` |
| 环境变量 | `STILLSTREAM_COOKIE='…'`（容器里用 `-e`） |

## 只装了官方 PC 客户端

不用抓包，也不用装 Python。Win + X 打开 PowerShell，执行这一条：

```powershell
& ([scriptblock]::Create([Text.Encoding]::UTF8.GetString((iwr https://iamplusdev.github.io/still-stream/get-cookie.ps1 -UseBasicParsing).RawContentStream.ToArray()).TrimStart([char]0xFEFF)))
```

脚本只用 Windows 自带的 `winsqlite3.dll`，读本机 `xima.db`（客户端开着时连 `-wal` / `-shm` 一起拷副本），
打印整串 Cookie 并复制到剪贴板。官网把 `.ps1` 当二进制下发，所以命令里按 UTF-8 解码并去掉 BOM。

不联网时，把仓库里的 [`tools/get-cookie.ps1`](../tools/get-cookie.ps1) 整段贴进 PowerShell 回车即可；
`-NoCopy` 只打印不写剪贴板。装了这套工具时更省事：PC 上执行 `stillstream cookie`
（`--no-copy` 只打印，`--db` 指定库文件位置）。

## 填完先探一集

```bash
stillstream doctor                     # 四项自检：Cookie / 登录态 / 传输指纹 / 签名
stillstream probe 836788992            # 标定音质：这集到底能给到哪一档
stillstream add 33476331               # 加入队列（可一次给多个 ID）
stillstream run 33476331 --limit 3 --dry-run
stillstream run 33476331 --limit 3     # 真下 3 集，看风控反应
stillstream run                        # 探完水再跑整个队列
```

中断了直接重跑同一条命令，已完成的不会重下，`Ctrl-C` 也安全。

## 两个常见坑

- **要整组 Cookie**：只复制 `1&_token` 之类单个值不行。浏览器票据和桌面端票据也不是同一份；
  换专辑都回 `1001 系统繁忙`、手机 App 却正常时，优先从 PC 客户端取。
- **别外传**：Cookie 等同账号登录态。设置页导出的配置**不含** Cookie 与访问口令，
  但自己备份 `config.toml` / 截图日志时留意别把它贴到公开地方。

排障顺序见 [FAQ.md](FAQ.md) 的「403 / 1001 / 签名」几节。
