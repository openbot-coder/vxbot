# bot0：容器内以 root 运行的高权限 Agent。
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

# 按锁文件安装依赖，单文件脚本无需安装包本身
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev

# 虚拟环境放在 /opt，宿主目录挂载到 /app 时不会被覆盖
ENV PATH="/opt/venv/bin:$PATH"

COPY bot0.py start.sh ./
RUN chmod +x /app/start.sh

USER root

ENTRYPOINT ["/app/start.sh"]
