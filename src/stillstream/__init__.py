# -*- coding: utf-8 -*-
"""stillstream（静流）：喜马拉雅 PC 通道批量下载 + Ting Reader 归档。

分层：
  M1 探测   曲目列表、权限校验、音质档位标定（probe / fetch）
  M2 下载   专辑循环、限速与风控、多专辑队列、任务库（run / add / jobs）
  M3 归档   移库、改正后缀、写标签、嵌封面（archive / renumber）
  Web       内置 HTTP 服务 + 单页控制台，Windows 与 Docker 共用（web）

许可：AGPL-3.0-only。核心接口口径与算法移植自
- https://github.com/aLIEz233/Ximalaya-Downloader-Next （AGPL-3.0）
- https://github.com/844704781/ximalaya_downloader （AGPL-3.0）
"""

__version__ = "0.2.14"
