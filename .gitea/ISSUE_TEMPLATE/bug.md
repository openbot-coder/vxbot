---
name: 缺陷修复
about: 线上/测试缺陷；需写清复现与最小修复范围
title: "fix: "
labels: type:bug, stage:triage, priority:p1
assignees: worker-chen
---

## 现象与复现

（版本 / 日志 / 最小复现步骤）

## 根因与修复范围

（最小变更；是否影响配置、部署或数据）

## 验收标准

- [ ] 回归测试覆盖根因
- [ ] 不影响既有发布流水线（develop / tag）

## 流水线

1. 评审冻结：白名单成员评论 `/approve` → `stage:approved`
2. 开发：建 develop 叠层 PR，正文写 `Fixes #<本 issue 号>`
3. 交付：PR approve + merge 后自动关单 → `stage:done`
