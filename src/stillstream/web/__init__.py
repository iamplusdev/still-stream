# -*- coding: utf-8 -*-
"""Web 形态：内置 HTTP 服务 + 单页 UI。

和命令行共用同一套 Store / runner / config，只是把「人肉敲命令」换成
浏览器点击。几个刻意的取舍：

- **不引 Web 框架**。只有 10 来个接口，`http.server` 够用；NAS 上装 FastAPI
  要多几十兆依赖，还多一层版本兼容问题。
- **每个请求自己开 Store**。sqlite 连接不能跨线程用，而下载线程会长时间
  持有自己的连接；WAL 模式下多开几个只读连接是最省事的方案。
- **内置 token 鉴权**。NAS 上必然要 `0.0.0.0` 暴露到局域网，没有口令等于
  把账号 Cookie 和整库文件交出去。配了 `[web] token` 就强制校验。
"""
from __future__ import annotations

from .api import Api
from .server import serve
from .worker import Worker

__all__ = ["Api", "Worker", "serve"]
