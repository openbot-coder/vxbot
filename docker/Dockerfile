# vxbot：容器内以非 root（uid 1000）运行的 Agent；高权限操作需显式授权。
# 只应在隔离环境中使用；运行时的 --privileged / docker.sock 挂载见 README。
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Agent 执行 shell 命令时常用的基础工具
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        procps \
    && rm -rf /var/lib/apt/lists/*

# 按锁文件安装依赖；不安装包本身，源码在 /app 直接运行（挂载后可热更新）
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

# 虚拟环境放在 /opt，宿主目录挂载到 /app 时不会被覆盖
ENV PATH="/opt/venv/bin:$PATH"

COPY vxbot/ ./vxbot/
COPY docker/start.sh docker/start.sh
RUN chmod +x /app/docker/start.sh

# 非 root 运行：uid 1000 对应宿主机常见普通用户，bind mount 目录仍可写
RUN if ! getent group 1000 >/dev/null; then groupadd -g 1000 vxbot; fi \
    && if ! getent passwd 1000 >/dev/null; then useradd -m -u 1000 -g 1000 -s /bin/bash vxbot; fi

USER 1000:1000

ENTRYPOINT ["/app/docker/start.sh"]
