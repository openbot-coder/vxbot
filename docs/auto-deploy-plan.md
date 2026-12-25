# 方案：Release 后自动部署到 vxbot prod 机器

> **2026-12-24 角色统一口径（以此为准，覆盖下文历史目标机描述）**：
> - UAT = `quant-host` / `home-gateway`（100.88.100.100，`/home/vex1023/uat/`，程序 `vxbot-uat`，只认预发布 tag，不配企微，禁止与 prod 共用同一机器人）
> - prod = `zd.vxquant.com`（zd-cloud，43.139.235.200）与 `proxy.vxquant.com`（us-onboard，43.135.162.242）两台机器；各机 `/home/qbot/deploy-vxbot.sh`（`DEPLOY_ROLE=prod`）cron 每 5 分钟只认 develop 正式 tag 部署 `/home/qbot/vxbot`
> - `openbot-worker`（100.88.77.77）为运维机，既非 UAT 也非 prod，本机自动部署已停用（2026-12-24）
>
> 状态：**已实施**（2026-12-13，下文 `qbot@100.88.77.77` 为历史记录，现按上述角色口径执行）。实际落地按 P2 变体：目标机 cron 每 5 分钟轮询 Gitea Release API（token 存 `/home/qbot/.gitea-token`），发现新 tag 即部署到 `/home/qbot/vxbot`、`uv tool install --reinstall . -e`（清华镜像）、supervisor 重启，失败自动回滚；首次 v0.6.3 与 v0.6.4 均部署成功。原方案讨论保留如下。

## 1. 目标

Gitea 发 Release（published）后，自动把对应 tag 的源码部署到 `qbot@100.88.77.77`，用 supervisor 常驻运行，workspace 为 `/home/qbot/`。

## 2. 已核查的现状

| 项 | 结果 |
|---|---|
| SSH `qbot@100.88.77.77`（用本机 `id_ed25519`） | ✅ 通，主机名 `openbot-worker` |
| 目标机 `uv` | ❌ 未安装 |
| 目标机 `supervisor` / `supervisorctl` | ❌ 未安装 |
| 目标机 sudo | ✅ 可用（免密） |
| 目标机 `/home/qbot/vxbot` | 不存在（首次部署） |
| 目标机现有 vxbot 进程 | 无 |
| GitHub runner → 目标机连通 | ⚠️ 未验证（内网 IP，GitHub-hosted runner 大概率不通） |

## 3. 关键决策：部署走哪条链路

### 方案 P1：GitHub Actions push 到目标机（你原本的设想）

在 `release-publish-pypi.yml` 末尾加 deploy job：runner 拉源码 → scp/rsync 到目标机 → 远程装 uv/supervisor → 重启。

- **风险**：GitHub-hosted runner 在 Azure 海外，能否连到内网 IP `100.88.77.77` 未验证，大概率不通。且需要把 SSH 私钥作为 GitHub secret（安全敏感）。
- 若选此方案，第一步必须先测 runner → 目标机连通。

### 方案 P2：目标机 pull（推荐）

不依赖 GitHub runner 的网络，由**目标机自己**定时从 Gitea 拉取并部署：

- 在目标机装一个定时器（cron 或 systemd timer），每分钟检查 Gitea 最新 Release tag
- 发现新 tag（或未部署过的 tag）→ 拉取源码到 `/home/qbot/vxbot` → `uv tool install . -e` → supervisor 重启
- 部署脚本放目标机 `/home/qbot/deploy-vxbot.sh`，日志写 `/home/qbot/deploy.log`
- 触发「Release 后」：通过轮询 Gitea Release API 实现（最多延迟一个轮询周期）

优点：不依赖 runner 网络、不需要把 SSH 私钥交给 GitHub、目标机自主可控。
缺点：不是严格「Release 事件即时触发」，有轮询延迟（可设 1 分钟）。

### 方案 P3：本机（home-gateway）中转

本机既能连 Gitea/GitHub 又能 SSH 到目标机，由本机 cron/webhook 监听 Release → 部署。依赖本机常开。

## 4. 部署脚本内容（P1/P2 共用的远程步骤）

假设 SSH 已通、uv/supervisor 已装：

```bash
#!/bin/bash
set -euo pipefail
TAG=<release tag>            # 从 Gitea Release API 取
SRC=/home/qbot/vxbot
cd /home/qbot
# 1. 拉源码（覆盖）
git clone --depth 1 --branch "$TAG" https://git.vxquant.com/vxquant/vxbot.git "$SRC.tmp" \
  || { rm -rf "$SRC.tmp"; git clone --depth 1 --branch "$TAG" ... "$SRC.tmp"; }
rm -rf "$SRC" && mv "$SRC.tmp" "$SRC"
# 2. 安装
cd "$SRC" && uv tool install . -e
# 3. supervisor 配置与重启
sudo tee /etc/supervisor/conf.d/vxbot.conf >/dev/null <<'EOF'
[program:vxbot]
command=/home/qbot/.local/bin/vxbot --workspace /home/qbot
user=qbot
autostart=true
autorestart=true
redirect_stderr=true
stdout_logfile=/home/qbot/vxbot.log
EOF
sudo supervisorctl update
sudo supervisorctl restart vxbot
sudo supervisorctl status vxbot
```

注意：
- `uv tool install . -e` 装的是命令行工具，二进制路径通常是 `~/.local/bin/vxbot`（要实测确认）
- workspace `/home/qbot/` 需要放 `.env`（API key / 企微凭据）——首次部署要人工配置，之后部署不能覆盖
- supervisor 配置里 `command` 要指向实际二进制路径

## 5. 首次准备（一次性，需你确认后我做）

1. 目标机安装 `uv`、`supervisor`（`sudo apt-get install supervisor`；uv 用官方脚本或 pip）
2. 确认 `/home/qbot/.env` 或 `config.json` 的凭据怎么来（首次手工放，之后保留）
3. 选 P1/P2/P3，并据此配置网络/密钥/定时器

## 6. 改动清单（取决于方案）

| 位置 | 改动 |
|---|---|
| Gitea `.gitea/workflows/release-publish-pypi.yml` | 若 P1：加 deploy job |
| 目标机 `/home/qbot/deploy-vxbot.sh` | 部署脚本（P2/P3） |
| 目标机 cron / systemd timer | 定时检查 Release（P2） |
| 本机 cron（若 P3） | 监听 Release 并触发目标机部署 |
| 目标机 `/etc/supervisor/conf.d/vxbot.conf` | supervisor 配置 |

## 7. 待审批决策点

1. 选 P1 / P2 / P3？（推荐 P2：目标机 pull，最稳且不依赖 GitHub runner 网络）
2. 首次部署是否由我通过 SSH 在目标机安装 uv + supervisor 并跑一次？
3. `/home/qbot/.env` 的凭据怎么提供？（保留现有 / 我生成占位 / 你手工放）
4. supervisor 的 `command` 用 `vxbot --workspace /home/qbot`（常驻服务）——确认企业微信凭据就绪后才启动，还是先装好不启动？

等你确认后我按选定方案实施。
