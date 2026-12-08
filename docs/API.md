# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 本班复核名单

`build-shift-review-roster` 从当前生效版本生成晚班复核名单，默认抽取 30 条
（`size` 取 1–100）。名单只描述当前 live 版本：规则更新产生新版本后，针对旧版本
的请求返回 409 `roster_version_stale`，需要重新生成。

- 仍处于 `block` 暂扣的来源不参与，其规则在 `withheld_records` 中回读。
- 曾被 `block`、随后由 `clear` 恢复的来源视为**可用**：规则正常进入名单，条目的
  `restored_source` 为 `true`，并集中列在 `restored_sources`；清除说明本身不改变
  这一判定。
- 仅带 `warn` 警示的来源保留在名单内，条目的 `source_status` 为 `warning`，普通
  来源为 `available`；警示条目集中列在 `warning_sources`。
- 名额按各容器在可用库中的占比用最大余数法分配，避免纸袋占多数时挤掉硬塑与稀有
  容器。`container_distribution` 同时回读全库（`library_share_pct`）、可用池
  （`eligible_share_pct`）与名单（`roster_share_pct`）的容器占比，
  `max_share_error_pct` 给出名单相对可用池的最大百分点误差，`tolerance_satisfied`
  表示是否不超过 `tolerance_pct`（3 个百分点）。当名额粒度本身无法满足 3 个百分点
  时（30 条中一席已占 3.33 个百分点），名单仍抽满并如实标注，而不是静默减员。
- 同一版本、同一入参的重复调用返回完全一致的名单；生成在数百条规则下远低于 300 毫秒。
