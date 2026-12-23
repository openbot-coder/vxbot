# 标准 Git Flow 工作流（vxbot）

> 本文档定义 vxbot 仓库的标准 Git Flow 分支模型与发布流程，与 CI/CD（Gitea Actions）配套使用。
> 任何分支保护规则变更以本仓库管理员在 Gitea 上的实际配置为准。

## 一、分支模型总览

| 分支 | 生命周期 | 来源 | 去向 | 说明 |
|------|----------|------|------|------|
| `main` | 永久 | release/hotfix 合入 | — | 生产发布线，每次合入即打 tag 发布 |
| `develop` | 永久 | feature 合入 | release | 集成开发线，始终保持可发布状态 |
| `feature/*` | 短期 | develop | develop | 新功能开发，如 `feature/rsi-framework` |
| `fix/*` | 短期 | develop | develop | 缺陷修复，如 `fix/tool-write-perm` |
| `release/x.y.z` | 短期 | develop | main + develop | 版本冻结期：只修缺陷，不做新功能 |
| `hotfix/x.y.z` | 短期 | main | main + develop | 线上紧急修复 |

命名规范：全小写，`/` 分隔类型，`-` 连接单词；禁止在受保护分支上直接开发。

## 二、日常开发流程（feature / fix）

1. 从**最新** `develop` 拉出分支：
   ```bash
   git fetch origin
   git checkout -b feature/xxx origin/develop
   ```
2. 小步提交，遵循 Conventional Commits（`feat:` / `fix:` / `docs:` / `test:` / `refactor:`）。
3. 推送分支并创建 **Pull Request，目标分支为 `develop`**。
4. CI 自动执行：`ruff check` + `ruff format --check` + `pytest`（覆盖率门禁 100%）。
5. CI 全绿后合并（merge commit，保留分支历史），删除 feature 分支。

## 三、版本发布流程（release）

标准流程与现有 UAT 标签做法并存；新版本默认走 release 分支：

1. 从 `develop` 拉出 `release/x.y.z`，并将 `pyproject.toml` 的 `version` 定稿为 `x.y.z`。
2. 冻结期内只允许 `fix:` 提交；在 `release/x.y.z` 上跑 UAT 验证。
3. 验证通过后：
   - PR 合入 `main`（CI 必须通过）；
   - 在 `main` 上打 tag：`git tag -a vx.y.z -m "release x.y.z"` 并推送 tag；
   - 基于 tag 创建 Gitea **Release（published）**——`release-publish-pypi.yml` 自动校验 tag 与版本一致后构建并发布 PyPI。
4. **回合 develop**：将 release 分支（或 main）的修复合回 `develop`，保证集成线不落后。
5. 删除 `release/x.y.z` 分支。

## 四、线上紧急修复流程（hotfix）

1. 从 `main`（或对应生产 tag）拉出 `hotfix/x.y.(z+1)`。
2. 修复并提交（`fix:`），PR 到 `main`，CI 通过后合并。
3. 打 tag `vx.y.(z+1)` 并发布 Release → 自动发 PyPI 补丁版本。
4. **必须回合 `develop`**（cherry-pick 或合并），防止下次正式发布时问题复发。
5. 删除 hotfix 分支。

## 五、分支保护与 CI 卡口

- `main` 与 `develop`：启用 status check（`CI / ci*`），CI 未通过的提交不得合入；禁用 force push。
- `required_approvals` 维持 0：因 qbot / openbot 等自动化账号参与推送，强制人工评审会阻塞自动化流程；代码质量由 CI 门禁（lint + 100% 覆盖率）保障，评审靠 PR 评论自觉完成。
- `master` 为历史遗留分支，已冻结，不再接收任何发布；请勿基于它开发。

## 六、版本号规则（SemVer）

`主版本.次版本.修订号`：
- **主版本**：不兼容的 API/行为变更；
- **次版本**：向下兼容的新功能（feature 分支累积）；
- **修订号**：缺陷修复（release 冻结期或 hotfix）。

tag 格式 `vx.y.z`，必须与 `pyproject.toml` 的 `version` 一致（release 工作流强制校验）。

## 七、CI/CD 对应关系

| 工作流 | 触发 | 作用 |
|--------|------|------|
| `.gitea/workflows/ci.yml` | 所有 push / PR | ruff lint + format check + pytest（覆盖率 100% 门禁），运行环境 `py313`（python:3.13-bookworm） |
| `.gitea/workflows/release-publish-pypi.yml` | release published / 手动 | tag-版本校验 → build sdist+wheel → twine 发布 PyPI |
| `.github/workflows/mirror.yml` | push | GitHub 镜像同步 |
