# syntax=docker/dockerfile:1
FROM python:3.12-slim

# 版本号与 git 提交在构建时注入（见 docker-push.sh），不注入也能正常构建，
# 只是 `docker inspect` 里看不到这层溯源信息。
ARG VERSION=dev
ARG REVISION=unknown
ARG CREATED=1970-01-01T00:00:00Z

LABEL org.opencontainers.image.title="Stillstream" \
      org.opencontainers.image.description="静流 · 喜马拉雅 PC 通道批量下载与归档" \
      org.opencontainers.image.source="https://github.com/iamplusdev/still-stream" \
      org.opencontainers.image.url="https://hub.docker.com/r/iamplusdev/still-stream" \
      org.opencontainers.image.documentation="https://github.com/iamplusdev/still-stream#readme" \
      org.opencontainers.image.licenses="AGPL-3.0-only" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}"

# WITH_TLS=1 会装 curl_cffi（真实 TLS 指纹，长批量更不容易被限流）。
# 少数架构（比如老款 ARM NAS）没有预编译轮子，那时用 --build-arg WITH_TLS=0，
# 会退回 requests，功能不受影响。
ARG WITH_TLS=1

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    STILLSTREAM_CONFIG=/config/config.toml \
    STILLSTREAM_DATA_DIR=/data \
    STILLSTREAM_LIBRARY_DIR=/library \
    STILLSTREAM_WEB_HOST=0.0.0.0 \
    STILLSTREAM_WEB_PORT=8765 \
    STILLSTREAM_INTERVAL=1800 \
    TZ=Asia/Shanghai

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN if [ "$WITH_TLS" = "1" ]; then pip install ".[tls]"; else pip install .; fi

# 非 root 运行；uid 固定 1000，方便在宿主机上 chown 挂载目录。
# /config 也一起 chown：命名卷第一次挂载时 docker 会把镜像里的属主复制过去，
# 这样「保存设置」才有写权限（bind mount 的属主由宿主机决定，chown 不影响）。
RUN useradd -u 1000 -m -s /bin/sh stillstream \
 && mkdir -p /config /data /library \
 && chown -R stillstream:stillstream /config /data /library

COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

USER stillstream
VOLUME ["/config", "/data", "/library"]
EXPOSE 8765

# 默认起 Web 控制台（浏览器管任务）；`command: ["loop"]` 退回纯后台循环
ENTRYPOINT ["/entrypoint.sh"]
CMD ["web"]
