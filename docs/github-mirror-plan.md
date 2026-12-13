# 方案：GitHub 侧定时从 Gitea 拉取镜像（方案 C）

> 状态：**待审批**，审批通过后才动手。2026-12-14

## 1. 目标与前提

在 GitHub 仓库 `openbot-coder/vxbot` 配一条 GitHub Actions，定时从 Gitea `https://git.vxquant.com/vxquant/vxbot.git` 拉取并强制镜像推送到 GitHub，使 GitHub 成为 Gitea 的只读镜像。

已验证前提：
- Gitea 仓库可**匿名** `git ls-remote` / `git clone`（无需 token）
- GitHub 目标仓库 `openbot-coder/vxbot` 已存在，public，当前 `gh` 账号 `openbot-coder` 有权限
- 本机（home-gateway）可访问 github.com 且 `gh` 已登录 → 可用 `gh` 创建文件 / 触发 workflow
- runner 所在机器连不上 github.com → 所以不用 runner 推，改由 GitHub 侧主动拉

未验证前提（实施第一步要测）：
- **GitHub-hosted runner 能否访问 `git.vxquant.com`（43.138.205.120，国内 IP）**——这是方案 C 的唯一硬风险。若不通，回退方案 A（本机定时推）。

## 2. 设计

### 2.1 触发

- `schedule`：cron 每 30 分钟一次（GitHub 定时在高峰有延迟，30 分钟可接受）
- `workflow_dispatch`：手动触发，便于验证与强制同步

### 2.2 流程

```yaml
name: Mirror from Gitea
on:
  schedule:
    - cron: '*/30 * * * *'
  workflow_dispatch:

permissions:
  contents: write

jobs:
  mirror:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout GitHub mirror
        uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - name: Fetch all from Gitea + tags
        run: |
          git remote add gitea https://git.vxquant.com/vxquant/vxbot.git
          git fetch --prune --tags gitea '+refs/heads/*:refs/remotes/gitea/*'

      - name: Mirror each branch to local
        run: |
          for ref in $(git for-each-ref --format='%(refname:short)' refs/remotes/gitea/); do
            branch=${ref#gitea/}
            git update-ref "refs/heads/$branch" "refs/remotes/gitea/$branch"
          done

      - name: Push (branches + tags, force)
        run: |
          git push --force origin 'refs/heads/*:refs/heads/*'
          git push --force origin --tags
```

要点：
- `fetch --prune --tags` 拿到全部分支与 tag，匿名即可
- `git update-ref` 把远端分支映射成本地分支，再 force push 到 origin（GitHub）
- force push 保证 GitHub 严格镜像 Gitea（包括历史重写、版本 tag）
- 使用 GitHub 自动提供的 `GITHUB_TOKEN`（`contents: write`），不需要额外 secret

### 2.3 安全/边界

- 只同步 `vxquant/vxbot` 一个仓库，不动其它
- GitHub 仓库是**只读镜像**——不要从 GitHub 侧改代码，否则下次同步被 force push 覆盖（README 加声明）
- workflow 文件放 GitHub 仓库的 `.github/workflows/mirror.yml`，**不放 Gitea 源码仓库**（避免 Gitea 的 CI 误读、避免把 GitHub 配置暴露给 Agent 的 workspace）
- tag 也同步（v0.6.0/v0.6.1/v0.6.2 等）

### 2.4 验证

1. `workflow_dispatch` 手动跑一次，确认 GitHub 仓库出现 Gitea 的 commit/tag
2. 在 Gitea push 一个小提交，等下一次 schedule 后确认 GitHub 跟进
3. 检查 GitHub 仓库 `git log` 与 Gitea 一致（同一 HEAD SHA）

## 3. 改动清单

| 位置 | 改动 |
|---|---|
| GitHub `openbot-coder/vxbot` | 新增 `.github/workflows/mirror.yml` |
| README（Gitea 源码仓库） | 加一句「GitHub 仓库为只读镜像，由 GitHub Actions 定时同步」 |

## 4. 风险

- **GitHub runner 访问不了 `git.vxquant.com`**：方案唯一硬风险，第一步先建一个最小 workflow 测 `git ls-remote`；不通则回退方案 A
- GitHub 定时延迟：高峰期可能延后数分钟
- force push 会覆盖 GitHub 上的任何手工改动——这是镜像的预期行为，需文档明确
- 匿名拉取依赖 Gitea 仓库保持 public；若转私有需在 workflow 加 token（Gitea token 作为 GitHub secret）

## 5. 待审批决策点

1. 同步间隔 30 分钟是否合适？（默认：30 分钟 + 手动触发）
2. 是否同步所有 tag？（默认：是）
3. 是否接受「GitHub 为只读镜像、force push 覆盖手工改动」？（默认：接受）
