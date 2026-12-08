# 当前目标

Agent 每完成一个任务会读取本文件并核验目标是否达成；达成后每 60 秒检查一次，直到文件内容发生变化（即下达新目标）。

## 目标

把企业微信（WeCom）智能机器人**以长连接（WebSocket）方式**接入 bot0：群里用户发来的消息作为任务交给 bot0 的 ReAct Agent 处理，执行结果回复到对应会话。

## 凭据

真实凭证已写入 `.env`（已 gitignore，禁止写入代码或提交到 git），通过环境变量读取：

- `WECOM_AIBOT_ID`：机器人 Bot ID
- `WECOM_AIBOT_SECRET`：机器人 Secret

## 参考

- 开发前必读：https://developer.work.weixin.qq.com/document/path/101805
- 获取调用凭证：https://developer.work.weixin.qq.com/document/62616
  - `POST https://qyapi.weixin.qq.com/cgi-bin/aibot/get_token`
  - `signature = lower_hex(sha256(secret + bot_id + time + nonce))`
  - Token 有效期 1 天，需缓存、不可频繁获取
- 长连接地址：`wss://openws.work.weixin.qq.com`

## 完成标准

1. bot0 启动时建立长连接并能接收机器人消息。
2. 收到的消息触发 Agent 任务，结果回复到企业微信对应会话。
3. Token 有缓存与过期刷新机制。
4. 新增依赖用 `uv add` 写入 `pyproject.toml` 与 `uv.lock`；接入说明更新到 `README.md`。
