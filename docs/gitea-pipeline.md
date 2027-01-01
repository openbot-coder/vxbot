# Gitea 项目流水线（最小闭环）

以 Gitea 为唯一事实源，把「需求 → 契约冻结 → 开发 → 交付」串成标准流水线。
不引入重型平台、不改 `main`/`develop` 分支保护、不触碰 tag 与 UAT/prod 部署。

## 阶段与触发

| 阶段 | 标签 | 触发条件 | 执行动作 |
|---|---|---|---|
| 待评审 | `stage:triage` | Issue `opened` | 无 `stage:*` 时补 `stage:triage` |
| 契约冻结 | `stage:approved` | 白名单成员在 issue 评论 `/approve` | 替换 stage 标签并回评确认 |
| 开发中 | `stage:in-progress` | PR `opened`/`reopened`/`ready_for_review` 且关联已冻结 issue | 替换 stage 标签 |
| 已交付 | `stage:done` | PR `closed` 且 `merged=true` | 替换 stage 标签、关闭关联 issue、回评 PR 号与合并 SHA |

关联语法：PR 标题或正文写 `Closes #N` / `Fixes #N` / `Resolves #N`（大小写不敏感，可多个）。
阶段外标签（`type:*`、`priority:*`、自定义标签）全部保留。所有写操作幂等，重复触发不重复回评。

## 约定

- **白名单**：`/approve` 仅接受 `PIPELINE_APPROVERS`（默认 `worker-chen,vex1023`）发出的评论，防止无关用户推进阶段。
- **Issue 模板**：`.gitea/ISSUE_TEMPLATE/feature.md`、`bug.md`，自动带 `type:*`、`stage:triage`、`priority:p1` 与 `assignee=worker-chen`。
- **分支与合并**：沿用既有保护——`develop` 叠层 PR、`CI / ci*` 全绿、worker-chen 1 approval 后按序合并（Gitea 28.1 评审事件为 `APPROVED`）。
- **发布**：仍走两段式——`develop` 打 `vX.Y.Z-rc*` → UAT，正式 tag → prod；不在本流水线内自动打 tag 或部署。
- **度量**：标签流转、issue/PR/tag 时间戳即数据源，按需出周期时间与交付清单。

## 一次性初始化

在 api-gateway 用 worker-chen token 执行（幂等，仅创建缺失标签）：

```bash
sudo -n python3 scripts/gitea_pipeline.py --bootstrap \
  --api-url http://127.0.0.1:3000/api/v1 \
  --token "$(cat /mnt/deploy/gitea/worker-chen_token.txt)"
```

本地演练（不发任何写请求）：

```bash
python3 scripts/gitea_pipeline.py --event /tmp/event.json --dry-run
```

## 安全与回滚

- 工作流只用 Gitea Actions job token（`secrets.GITHUB_TOKEN`），通过环境变量传给脚本，不进 argv/日志；API 地址用公网 `https://git.vxquant.com/api/v1`（runner 访问不了 loopback）。
- 回滚只需禁用/删除 `.gitea/workflows/project-pipeline.yml`（revert 对应 PR），已写入的标签与 issue 状态保留，不影响历史代码与部署。
- 后续衔接：刚合入的 Gateway P0（企微 Channel + 登记制任务）可承接阶段提醒与日报，但事实源仍在 Gitea。
