---
name: 功能需求
about: 新功能 / 新契约；评审通过后评论 /approve 冻结
title: "feat: "
labels: type:feature, stage:triage, priority:p1
assignees: worker-chen
---

## 背景与目标

（要解决什么问题；关联设计/评审结论）

## 验收标准

- [ ] 契约/边界明确（含不做什么）
- [ ] 测试与 CI 门禁覆盖
- [ ] 发布/回滚方式明确

## 流水线

1. 评审冻结：白名单成员评论 `/approve` → `stage:approved`
2. 开发：建 develop 叠层 PR，标题/正文写 `Closes #<本 issue 号>`
3. 交付：PR approve + merge 后自动关单 → `stage:done`
