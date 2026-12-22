# 上游差距审查与维护路线图（`wb-proxy v2.1.3` vs `workbuddy2api + workbuddy-manager v2.12.8`）

- **审查日期**：2026-12-21
- **统一简称约定**：
  - **`hub`** = `workbuddy2api-hub`（容器 `wb-proxy`，端口 `8788`，自维护版本）
  - **`panel`** = `workbuddy2api-panel`（容器 `workbuddy2api` `7863` + `workbuddy-manager` `7864`，新版本，过渡期仅保留 API 代理）
- **老项目基线（自维护主体）**：`workbuddy2api-hub v2.1.3`（容器 `wb-proxy`，commit `5a95e488`，构建于 `2026-11-13`）
  - 架构：单进程 Python（`app/` 共 41 个 `wb_*.py` 模块，约 5.5 万行）+ 内置 Go TLS 指纹桥 `app/bin/wb-tls-bridge` + `app/dashboard.html`
- **对照基线（Unraid 在运行新方案）**：`workbuddy2api v2.12.8`（Go 网关）+ `workbuddy-manager v2.12.8`（FastAPI 后端 23 个 router + 41 个 service + Next.js 前端）+ `wb-docker-monitor`（nginx docker.sock 只读代理），构建于 `2026-12-18`
- **文档目的**：完整留存代码级与现场运行级审查结论、已确认的维护决策与暂缓项，防止后续迭代丢失上下文。

> 本文档不含任何真实 `API_KEY`、管理员密码或账号凭证原文；账号仅以 UID 前 8 位标识。

---

## 第 0 章：Unraid 现场诊断结论（两项核心故障根因）

### 0.1 新方案签到/任务长期失败，且存在 Refresh Token 互踢高危隐患

从 `workbuddy-manager` 的 SQLite `task_logs` 与 `account_risk_events` 现场查证：

1. **同一批 3 个账号同时挂载在两套容器中**：`acct-cn-1`（CN）、`acct-intl-1`（Global）、`acct-intl-2`（Global）同时由老容器 `wb-proxy` 和新容器 `workbuddy2api-panel` 调度。
2. **每天整点并发撞限流**：北京时间 `09:00:00`，老项目 `wb-proxy` 抢先打到腾讯并完成签到（拿到 `+100` 积分包）及猫猫旅行派出；同一秒新容器 `workbuddy2api` 请求撞上：
   - `checkin` / `user-resource` → `upstream soft_rate (http 429): {"error_msg":"Too Many Requests"}`
   - `travel` → `skip (traveling record=...)` / `skip (daily limit reached)`
3. **部分任务开关本身关闭**：`workbuddy2api` 容器内 `/app/config.json` 中 `school_enabled: false`、`cat_enabled: false`。
4. **高危风险（掉登）**：腾讯 OAuth `refreshToken` 为**一次性轮换**。两套容器长期共用同一批账号，一旦保活时间窗口接近重叠，后发起刷新的一方必然撞上 `12153 invalid_grant: refresh token revoked`，整条登录态作废、必须重新扫码。

### 0.2 `503 no_healthy_account` 报错的实证根因（澄清与暂缓项关系）

你怀疑新项目频繁报 `no_healthy_account` 是「跨域负载均衡」或「慢号降权」引起。经现场核查 **`workbuddy2api /status` 与容器实时日志**：

- **排除项**：
  - `cross_realm` 实际未开启（`config.json` 中无该字段，默认为 `off`）。
  - `speedhealth` 慢号降权默认只观察不修改，且当前账号无冷却/熔断。
  - `/status` 实时快照：`total: 3, healthy: 3, cooling: 0, disabled: 0, breaker_fails: 0, consecutive_fails: 0`。
- **实际根因：并发槽位打满（`in_flight_full` 饱和）**：
  - `/status` 显示：`in_flight_full: 2`，`realm_totals.global: {total: 2, healthy: 2, in_flight_full: 2}`，两个国际版账号的 `in_flight` 均顶满为 `2`（默认 `max_in_flight_global: 2`）；国内版单号 `in_flight: 1`（默认 `max_in_flight: 3`）。
  - 容器日志显示线上存在大量并发的**非流式（`sync`）`24,000` token** `deepseek-v4.1-flash` 大请求，单条耗时 `80s ~ 108s`（且偶发 `120.0s` 超时 `502`）。
  - 所有槽位被长请求占满后，新进请求在 `0.0s` 内无可用空闲槽位，Go 网关直接返回 `503`（`no_healthy_account`）：
    - 例：`#390 09:40:33 cn:deepseek-v4.1-flash sync 503 - total=0.0s`
    - 例：`#392 09:40:57 global:deepseek-v4.1-flash sync 503 - total=0.0s`
    - 例：`#424 / #425 09:45:02 global:deepseek-v4.1-flash sync 503 - total=0.0s`
    - 例：`#404 / #440 cn:deepseek-v4.1-flash sync 502 total=120.0s`

**结论**：`no_healthy_account` 是「3 个账号（CN 1、Global 2）承接高并发长耗时 `sync` 请求 + 120s 上游超时」导致的槽位耗尽，与跨域均衡和慢号降权无直接因果关系。后续切换回老项目 `wb-proxy` 后，同样需要关注 `account_max_concurrent`、流式优先与上游超时配置。

---

## 第 1 章：12 大子系统全维度能力对照矩阵

| # | 子系统 | 老项目 `wb-proxy v2.1.3`（自维护） | 新方案 `workbuddy2api + manager v2.12.8` | 优势/差距判断 |
| --- | --- | --- | --- | --- |
| 1 | 架构与部署 | 单进程一体化（Python + 内置 `wb-tls-bridge` + 单页 `dashboard.html`），单容器无调度冲突 | 三容器（Go `wb2api` + FastAPI/Next.js `manager` + nginx `wb-docker-monitor`），双套调度易互踩、需日志回填、挂载 `docker.sock` 代理 | **老项目架构更简、更适合个人维护** |
| 2 | 域路由、出站身份、版本、代理与传输 | 3 套出站身份（桌面 `workbuddy` / `vscode` / `cli`）、`wb-tls-bridge` 指纹桥、版本已升级至 `5.11.3`（`WB_UA_STYLE` 默认单段桌面 UA + `/v3/config` 强制三段 CLI UA）、`WB_DEVICE_HEADERS` 开关、多出口代理槽位 + `wb_subbridge` 订阅桥、**Phase 3 已补齐 `socks5://`（本地 DNS）与 `socks5h://`（远端 DNS）区分（保留 TLS SNI/证书校验）** | 桌面版本已跟进 **`5.11.3`**、默认单段 UA（`/v3/config` 强制三段 CLI UA）、`device_headers: hub \| off` 开关、计费与对话指纹统一、`socks5://` 与 `socks5h://` DNS 区分、`http2` 开关、>64KB 非 CLI gzip 请求体 | **老项目身份/TLS/订阅桥更强，版本、UA 策略与 SOCKS5 DNS 区分已追平** |
| 3 | 对话/Responses/Anthropic 协议与错误码 | 支持 `/v1/chat/completions`、`/v1/completions`、`/v1/responses`、`/v1/messages`、`parallel_tool_calls` 透传、`11-128` 指纹清洗与 dump、`/v2` → `/console` 兜底、多模态数组 `system` 搬运、`<model_identity>` 清洗、`429 + 6020` 免罚、`11101` 直返 400、流式 `tool_calls` 空 `id` 保护、`120s` 空闲超时 + 客户端断连中止、**Phase 3 已支持热配指纹清洗规则（`sanitize_extra_features` / `sanitize_extra_rewrites`）** | `/v2` → `/console` 渠道校验兜底、多模态数组 `system` 搬运抢救（#479）、assistant `<model_identity>` 清洗（#522）、`429 + 6020 queue.waiting` 不罚号（#416）、`11101` 不支持内容类型直返 400（#530）、流式 `tool_calls` 空 `id` 保护（#547）、120s 无有效 `data:` 事件超时 + 客户端断连中止上游、Anthropic/Responses 协议细节补齐（#527） | **核心协议修复与热配指纹规则已对齐** |
| 4 | 账号池调度与风控冷却 | `wb_accounts.py` 有硬熔断（3 次 / 30m~6h）、软降权 `degrade`（5 次 / 10m~2h）、`wb_egress.py` 出口退避、会话亲和 `pick_for_session`、`wb_pool_scope` 文本/媒体分池、`realm_fallback_enabled`、低积分与每日限额保护、临期积分优先、**Phase 3 已补齐裸模型名跨域均衡 `cross_realm_mode`（`off`/`merge`/`cn_first`）、`wb_cost_ledger.py` 每请求平均积分成本账本 + `idle_weight_per_hour`/`idle_weight_max` 空闲加权** | 增加 `idle_weight_per_hour` 空闲加权防饥饿、`cost_explore_interval` 成本探索 + 平均每请求积分口径纠错、`6004` 软窗口过期不抹除硬重置时间（#422）、`session_sticky` TTL/GC；PR #536 `cross_realm`（`off`/`merge`/`cn_first`） | **核心调度、成本账本、空闲加权与跨域均衡已齐备（`speedhealth` 仍暂缓）** |
| 5 | 计费、积分与用量统计 | `get-user-resource-summary` + 分页拉取免费/付费包、已过滤 `CapacityUnit=point`（仅计 `credit`/`credits`/空）、`wb_pricing.py` OpenRouter 价目估算、`/v1/balance-summary`、`/usage/*` 多维统计；`/v1/credits` 与 `/api/usage/token/` **暂缓** | 仅统计 `CapacityUnit` 为 `credit`/`credits`/空（过滤 `point` 资源点包 #534/#535）、积分包按 `CreateTime` 与正向差额记账（#414/#415）、当日到期金额合并（#434）、DeepSeek 官方价目 `pricing.json`、`/v1/credits` 与 `/api/usage/token/`（**暂缓**） | **`CapacityUnit` 过滤已修复；客户端余额兼容接口按决策暂缓** |
| 6 | 鉴权、登录、保活与新号激活 | 扫码登录、静态 API Key（`ck_`/`pt_`）、`wb_atrest.py` 桌面端加密凭证解密、单号 `_refresh_lock`、保活 72h 提前量 + 14 天保底 + 串行防 429 + 连续 2 次 401 标「需重登」、**Phase 3 已补齐 `wb_region.py` 国际版地区完善与 `/billing/ide/trial` 一次性加油包激活（幂等码 `14051`）** | 保活 72h 提前量 + 14 天保底 + 无到期 24h 节流 + 串行间隔防 429 + refresh 短指纹日志、双进程采纳磁盘新 token、连续 2 次 401 标「需重登」（#515/v2.12.0）、重登严格锁 UID 与 realm（#426）、手机号登录 state TTL 15 分钟、**`global_region.py` 国际版地区完善 + `/billing/ide/trial` 加油包** | **保活防 429、失活判定与国际版地区/Trial 激活已齐备** |
| 7 | 签到、猫猫旅行、任务与活动 | 国内签到、猫猫旅行、`wb_tasks.py` 成长任务（含 `expert_use_*`、`skill_share`、`black_cat` 夜猫子、`school_season` 校园日、补签/抽奖/兑换）、`wb_webagent.py` 国际版网页 ACP 每日活跃 + 300 条随机提示词、`wb_activity.py` 历史记录、**Phase 3 已补齐活动故障补偿查询/自动与手动领取（`/billing/meter/compensation-status`、`/claim-compensation`）及账号级 `skip_tasks`（只转发不做任务、保活不断）** | 新增 **活动故障补偿查询/领取**（`/billing/meter/compensation-status`、`/claim-compensation`）、账号级 **`skip_tasks`**（只转发不做任务，保活不断）、独立 `school_open_day_2026.py` 开学季脚本 | **老项目活动主体更全，故障补偿与 `skip_tasks` 已补齐** |
| 8 | 模型目录、能力判定与探测 | `/v3/config` 拉取 + 落盘存档、`wb_catalog.py` 内置目录、`wb_modelsdev.py` 四级 context/output 查找、`wb_tiers.py` PRO 档位、`wb_probes.py` 输出上限探测、`wb_quota_scan.py`、`wb_window_probe.py`、模型别名 | `/v3/config` 强制三段 CLI UA（#502）、**`modelrecovery.py` 低频复查 `11102` 误标**、**`native_modalities.json` 权威模态表**（排除视频/图片生成模型进 chat 列表 #461）、`-free` 后缀免费筛选（#446）、模型兜底映射（#173） | **老项目探测体系更强；新方案在 `11102` 自愈、UA 门禁与模态过滤上有补充** |
| 9 | 扩展能力（媒体/搜索/外部平台/客户端注入） | **独有**：`wb_media*.py` 生图/生视频、`wb_webtools.py` 本地爬虫 `web_search`/`web_fetch`、`wb_codearts*.py` 华为云 CodeArts、`wb_subbridge.py` 代理订阅桥、`wb_agents.py` 本地 CLI/IDE 一键接入 | 上游原生搜索透传 **`/v1/tools/search`**（#430，非本地爬虫）、`keyexport`/`keyimport` 导出到 `cc-switch`/`ZCode` | **老项目扩展能力大幅领先；新方案的 `/v1/tools/search` 可作互补候选** |
| 10 | 多密钥、安全、CORS 与访问控制 | `wb_settings.py` 多 Key、模型白名单、允许账号列表、每日 Token 限额、单 Key 出口绑定、基础 CORS 前缀（`/v1` 等）、面板 PBKDF2 密码、`WB_TRUSTED_PROXIES` | **数据面 CORS 白名单面板热配**（#445）、**全局入站 IP CIDR 白/黑名单 + 每 Key IP 数上限 + 访问日志**、**登录全局跨 IP 失败限速**（防分布式爆破）、**`WB_KEY_CUSTOM_ENABLED` 自定义 `sk-` 密钥**（#447）、**`tokensvc.py` 管理面作用域化 API Token**、**`GET /api/keys/{id}/usage`**（#531）、红包分发（不建议搬）、物理多上游（个人可不需要） | **新方案在公网暴露安全、管理 Token 与精细限流上更完善** |
| 11 | 可观测性、测试台与主动告警 | `wb_logstore.py` 可选 SQLite 日志环（已带行数/天数/字节上限）、`11-128` 现场 dump、仪表盘延迟分位统计、**Phase 3 已补齐按需开启的 `wb_tap.py` Trace Tap 轨迹抓包回放（默认关闭零开销 + 脱敏 + 双视角 + Diff + HTML 导出）** | **Trace Tap 轨迹抓包回放**（#410，客户端/网关双视角 + HTML 导出）、**`Playground` 内置聊天测试台**、**TTFB 首帧 vs TTFT 首字分离**、**`accountrisk.py` 持久化风险预警中心**、**`watchdog.py` 上游网页结构指纹监控（LLM/规则 + SMTP/QQ AstrBot 告警）**、**7 天未活动弱提示**（#523）、账号全局备注与拖拽排序 | **Trace Tap 已追平；Playground、Watchdog 与 Risk 中心留作 Phase 4 候选** |
| 12 | 存储治理、备份与更新机制 | **Phase 3 已补齐 `wb_usage_gov.py` + `wb_usage_io.py` 对 `usage.jsonl` 的大小/天数原子轮转、gzip 压缩归档与过期清理（兼容增量 checkpoint）**；`wb_update_portable.py` 便携更新（需改为本地维护） | SQLite `dbmaintenance.py` 自动清理过期行 + 手动 `VACUUM` + WAL 不支持时自动降级 `DELETE`（#538）、`pgsync.py` 异地 PG 备份、Upstash Redis、`updater.py` 签名摘要强校验、多阶段 Alpine 构建 + 静态资源 gzip | **`usage.jsonl` 体积治理与 Tap WAL 降级已补齐** |

---

## 第 2 章：第一层审查 —— 老项目已有功能的上游协议与稳定性迭代清单

> 本章仅列**代码核实老项目确实缺失或落后**的项；已核实无需重复改造的项见本章末尾说明。

### P0 —— 上游协议与账单准确性强相关（建议首批实施）

1. **出站桌面版本号升级至 `5.11.3` + 默认单段 UA + `/v3/config` 强制三段 CLI UA**（新方案 `#497`、`#502`）
   - **老项目位置**：[wb_identity.py](../app/wb_identity.py#L74-L87)、`desktop_ua()`、`wb_proxy.py` `/v3/config` 拉取逻辑
   - **问题**：当前默认版本停在 `5.8.3`（CN）/ `5.9.4`（Global），对话默认发三段式 UA `WorkBuddy/5.9.4 workbuddy-ai/5.9.4 CLI/2.165.0`。
   - **改进**：默认版本升至 `5.11.3`（保留 `identity_versions` 面板覆盖），支持 `ua_style: desktop | cli`（默认单段 `WorkBuddy/5.11.3` / `WorkBuddy AI/5.11.3`），同时确保 `/v3/config` 请求强制走三段式 CLI UA，避免被上游 `400 code 12403` 拒掉导致模型目录为空。

2. **积分余额解析过滤 `CapacityUnit`（排除 `point`，兼容 `credit` / `credits`）**（新方案 `#534`、`#535`）
   - **老项目位置**：[wb_accounts.py](../app/wb_accounts.py#L3282)、[L3515-L3521](../app/wb_accounts.py#L3515-L3521)
   - **问题**：老项目只存了 `unit` 字段，汇总求和时**未过滤单位**，腾讯新增的 15000 点「Buddy AI 体验版资源点包」（`CapacityUnit=point`）会被误算进对话余额，导致 `reserve_credits` 和选号排序失真；国际版 Bonus Pack 单位是单数 `credit`。
   - **改进**：总计与到期列表均只计入 `unit` 小写后在 `("", "credit", "credits")` 内的套餐包。

3. **渠道校验 `11-128` 三项防线补强**（新方案 `#479`、`#522`、`/console` 兜底）
   - **老项目位置**：[wb_proxy.py](../app/wb_proxy.py#L324)、`11-128` 清洗与重试逻辑
   - **改进**：
     1. `/v2/chat/completions` 仅在命中渠道校验时回退 `/console/chat/completions`（平时仍走 `/v2` 避开 `/console` WAF 规则）；
     2. system-to-user 搬运抢救兼容「文本 + 图片」多模态数组形态的 user `content`（将 system 文本作为首条 text part 插入，保留图片）；
     3. 出站前清洗 assistant 正文与思维链中回流的 `<model_identity>` 标签及上游注入身份句，防止混元等模型循环报「存在提示词注入」。

### P1 —— 网关稳定性、错误码精细化与协议兼容

4. **`429 + 6020 queue.waiting` 全局排队免罚**（新方案 `#416`）
   - 识别上游全局排队错误后，不冷却、不累计失败/熔断计数、不盲目换号，直接透传 429 给客户端等待。

5. **`11101` 不支持的内容类型首遇直返 400**（新方案 `#530`）
   - 对 `input_audio` 等请求体本身不被上游支持的 `11101` 错误，首遇即返回 400 透传原文，不轮询整池、不误报 503、不罚号。

6. **流式工具调用空 `id` 保护与补全**（新方案 `#547`）
   - 首片已有有效 `id`/`name` 时，忽略后续分片里的空 `id`/`name` 防止覆盖 `call_id`；首片缺失 `id` 时补 `call_wb_...`，缺失 `type` 时补 `function`，允许后续分片补全工具名。

7. **按真实 `data:` 事件计时的流式空闲超时 + 客户端断开中止上游**（新方案 `v2.12.0`）
   - **老项目位置**：[wb_proxy.py](../app/wb_proxy.py#L17768-L17798)
   - 当前仅依赖 socket 读超时（默认 300s），上游只发保活心跳不发正文时会长期挂死占满槽位（这与第 0.2 章的 `in_flight_full` 饱和密切相关）。改为默认 120s 无有效 `data:` 事件（含工具调用增量）即断开，并监听客户端断连立即中止上游连接。

8. **Anthropic / Responses 协议细节补齐**（新方案 `#527`、Responses 孤儿结果）
   - `tool_result.is_error` 追加 `[tool error]` 标记；`content_filter` 映射为 `refusal` / `incomplete`；interleaved thinking 防止 content block 重叠与 signature 累积；透传 `top_k` 与 function tool `strict`；Responses 补发 `response.in_progress` 并处理孤儿 `function_call_output`。

9. **Token 保活防 429 节流 + 连续 2 次 401 标「需重登」**（新方案 `v2.12.0`、`#515`）
   - **老项目位置**：[wb_scheduler.py](../app/wb_scheduler.py#L54)、[wb_accounts.py](../app/wb_accounts.py#L2273-L2315)
   - 保活由 48h 收紧/对齐为：72h 内到期才刷 + 至少每 14 天刷一次 + 无到期时间按 24h 节流 + 账号间串行间隔；刷新失败日志打印 refresh token 短指纹（便于定位 `12153` 不泄露凭证）；积分查询连续 2 次返回 401 后立即标「需重登」，不再继续显示旧余额。

10. **`11102` 模型误标低频复查自愈 + `6004` 硬重置时间保护**（新方案 `modelrecovery.py`、`#422`）
    - 避免偶发 `11102` 将可用模型永久锁死，以及签到解冻误抹活跃的 `6004` 模型级限流重置时间。

11. **设备指纹头 A/B 开关 + 重登 UID/Realm 强校验 + 扫码 state TTL 放宽**（新方案 `#514`、`#516`、`#426`）
    - 增加 `device_headers: hub | off` 开关，方便排查风控与 A/B 对比；从某账号点「重登」时强制锁住原 UID 和 realm，扫错号拒绝覆盖；扫码/手机号短信登录 state TTL 放宽至 15 分钟（900s）。

### P2 —— 运维健壮性与性能体验（Phase 3 已完成 12–15；16 留作后续可选）

12. **热配指纹清洗规则**（`sanitize_extra_features` / `sanitize_extra_rewrites`）：✅ **Phase 3 已完成**（`wb_settings.py` + `wb_proxy.py` + `dashboard.html` 热生效，仅作用于 `system`/`developer`/`assistant`）。
13. **`socks5://` 与 `socks5h://` DNS 解析区分**（`#503`）：✅ **Phase 3 已完成**（`wb_upstream_pool.py` + `wb_accounts.opener_for_proxy()`，`socks5://` 本地解析 IP、`socks5h://` 远端解析，TLS SNI 与证书校验保留原域名）。
14. **成本账本指标纠错 + 空闲加权防饥饿**：✅ **Phase 3 已完成**（`wb_cost_ledger.py` + `wb_accounts.py` + `wb_settings.py`，按每请求平均积分评估、过滤 `<50` token 探针与单次 0 积分直判免费；引入 `idle_weight_per_hour` / `idle_weight_max` 平滑加权）。
15. **`data/usage/usage.jsonl` 体积治理**：✅ **Phase 3 已完成**（`wb_usage_gov.py` + `wb_usage_io.py` + `wb_scheduler.py` + `wb_proxy.py`，支持按 MB/天数原子轮转、`.jsonl.gz` 压缩归档、过期归档清理、`GET /usage/governance` 与 `POST /usage/rotate`，且全量/窗口统计与 checkpoint 兼容归档分段）。
16. **大请求 gzip 与 `11-128` 兼容**（`#297`、`#303`）：留作后续可选优化（非 CLI 身份下超过 64KB 请求体可选 gzip 压缩）。

### 已核实无需重复改造的项（老项目已具备）

- `parallel_tool_calls` 透传与响应回显（[wb_proxy.py](../app/wb_proxy.py#L20298-L21211)）
- 成长任务 `expert_use_*`、`skill_share`、夜猫子 `black_cat`、校园日 `school_season`（[wb_tasks.py](../app/wb_tasks.py#L59-L225)）
- 单号并发刷新锁 `_refresh_lock`（[wb_accounts.py](../app/wb_accounts.py#L1261-L2278)）
- 多密钥模型白名单、允许账号列表与每日 Token 限额（[wb_settings.py](../app/wb_settings.py#L495-L1105)）
- 硬熔断 `breaker` 与软降权 `degrade` 双层退避、出口退避 `wb_egress.py`、日志 SQLite 环裁剪 `wb_logstore.py`

---

## 第 3 章：第二层审查 —— 老项目缺失新功能的分层决策清单

### A. 已在 Phase 3 落地（R1 + L2-1 ~ L2-4）

| 编号 | 新特性 | 落地模块 / 端点 | 状态 |
| --- | --- | --- | --- |
| R1 | **裸模型名跨域负载均衡（`off` / `merge` / `cn_first`）** | `wb_settings.py`（`cross_realm_mode` 默认 `off`）、`wb_accounts.py`、`wb_pool_text.py`、`wb_proxy.py`（严格低于 `/u/<ref>/`、Key 绑定、`?realm=`、`X-Realm`；独占模型自动直达独占区；`/v1/models` 合并去重）、`dashboard.html` | ✅ **已完成** |
| L2-1 | **活动故障补偿自动/一键领取** | `wb_tasks.py`（`POST /billing/meter/compensation-status` 与 `/claim-compensation`，不带 `/v2`，基址 `www.codebuddy.cn`）、`wb_scheduler.py`（默认开启自动领 `compensation_auto_claim`）、`wb_proxy.py`（`GET /accounts/compensation`、`POST /accounts/compensation/claim`、`/tasks/compensation`）、`dashboard.html` | ✅ **已完成** |
| L2-2 | **国际版新号地区完善 + Trial 加油包激活** | `wb_region.py`（`/billing/area/get-country-code`、`/get-user-area-info`、`/console/login/account`、`/auth/realms/copilot/overseas/user/register`、`POST /billing/ide/trial` 幂等码 `14051`）、`wb_accounts.py` 登录钩子、`wb_proxy.py`（`GET /accounts/region/info`、`POST /accounts/region/submit`、`POST /accounts/trial/claim`）、`dashboard.html` | ✅ **已完成** |
| L2-3 | **账号级「只转发、不跑成长任务」开关** | `skip_tasks` 与 `tasksEnabled` 双向兼容（`wb_accounts.py`、`wb_scheduler.py`、`wb_proxy.py`、`dashboard.html`），关闭任务时不影响 API 转发与 Token 保活 | ✅ **已完成** |
| L2-4 | **按需开启的「轨迹抓包回放（Tap）」** | `wb_tap.py`（默认关闭零开销、落盘前脱敏、WAL/DELETE 自动降级、Client vs Gateway 双视角、SSE 重建、结构化 Diff、单文件静态 HTML 导出）、`wb_proxy.py`（`/tap/*` + `DELETE /tap/sessions/<id>`）、`dashboard.html`（`轨迹` 主页签） | ✅ **已完成** |

### B. Phase 4 候选项（待确认是否追加，L2-5 ~ L2-9）

| 编号 | 新特性 | 参考模块 / 说明 | 适用场景 |
| --- | --- | --- | --- |
| L2-5 | **上游网页改版监控（Watchdog）** | `watchdog.py`：结构指纹 + diff + LLM/规则判读 + 只读查补偿 + SMTP/QQ（AstrBot）告警 | 腾讯改版或上线新活动入口时主动提醒（含 SSRF/重定向内网防护） |
| L2-6 | **内置聊天测试台（Playground）** | `routers/playground.py` | 不需建 Key 即可在后台网页直接测试模型、流式与思考输出 |
| L2-7 | **上游原生搜索透传 `/v1/tools/search` + 安全增强** | `#430`、数据面 CORS 白名单热配（`#445`）、全局入站 IP CIDR 白/黑名单、登录全局跨 IP 限速 | 有外网暴露或想省本地爬虫搜索维护时价值高 |
| L2-8 | **账号风险持久化预警中心 + 弱提示优化** | `accountrisk.py`、7 天未活动弱提示（`#523`）、当日到期多包合并显示（`#434`）、单号刷新积分、TTFB vs TTFT 首帧/首字分离 | 提升日常巡检可读性与问题定位效率 |
| L2-9 | **管理面作用域化 API Token + 自定义 `sk-` 密钥 + 兜底模型映射** | `tokensvc.py`、`#447`、`GET /api/keys/{id}/usage`（`#531`）、`modelmap.py` 兜底模型、`native_modalities.json` 模态表 | 方便脚本自动化对接与多客户端迁移 |

### C. 仍明确暂缓执行（依用户决定）

- **慢号自动识别临时降权（`speedhealth.py`）**
  - 按决策**继续暂缓执行**，避免高并发长请求场景下误判降权。
- **客户端余额兼容接口（`/v1/credits`、`/api/usage/token/`）**
  - 按决策**继续暂缓执行**，现有余额查询统一走 `/v1/balance-summary` 与管理面板。
- *（注：原暂缓的「裸模型名跨域负载均衡 `off` / `merge` / `cn_first`」已按 Phase 3 需求解冻并落地，默认仍保持 `off` 与现有 `realm_fallback_enabled` 兼容。）*

### D. 明确不建议照搬（架构冗余 / 商业多租户 / 时效活动）

- `wb-docker-monitor` nginx sidecar 与 stdout 日志回填（单进程 `wb-proxy` 天然无此需求）
- PostgreSQL 异地备份 `pgsync.py` 与 Upstash Redis 分布式状态（个人单机过度设计）
- 红包分发 `redpacket.py`（多租户推广用途）
- 独立开学季活动脚本 `school_open_day_2026.py`（具时效性，需先实测活动是否仍在期）
- 五语种前端 / Windows 启动器细节

---

## 第 4 章：推荐分阶段维护路线图

- [x] **Phase 0：止血与基线实测**（实测与执行详情见 本地 Phase 0 基线实测记录，2026-12-21 已全部完成）
  - [x] 已解除 `hub` 与 `panel` 的重复签到/任务/保活冲突：`panel` 侧 `workbuddy2api` 6 项调度开关全关（已重启生效）、`workbuddy-manager` 的 `claim` 已关；`hub` 独占签到/任务/保活，且已关闭 `compose.manager/autoupdate.json` 与 `hub` `settings.json` 中的失效自动更新
  - [x] 在 `hub`（`wb-proxy`，`8788` 端口）执行最小化只读/单条实测：`/v1/models`（Intl 17 / CN 26）、积分与 `CapacityUnit` 检查、CN/Global 对话与 Responses 均 `200`（Anthropic 默认关闭回 `400`）；已核查 `realm_fallback_enabled: true`、`account_max_concurrent: 0`，且两套容器 Token 已分叉
  - [x] 已查明并修复 [last_result.json](#) 中 `2026-12-21` 自动更新失败根因（GHCR 镜像已删返回 `Error response from daemon: denied`）
- [x] **Phase 1：P0 上游协议与账单补丁**（2026-12-21 已完成，`tests/test_phase1_p0.py` 14/14 单测通过，并已构建 `wb-proxy-local:e5890b9` / `latest` 部署至 Unraid `hub` 实测双区全通）
  - [x] 升级默认版本至 `5.11.3` + `WB_UA_STYLE`（默认单段桌面 UA，`cli` 可切回三段）+ `billing_ua()` 动态跟随版本覆盖 + `/v3/config` 强制三段 CLI UA
  - [x] 过滤 `CapacityUnit=point`，仅统计 `credit` / `credits` / 空（同时覆盖 CN `summary_pkgs`、`free_accs`/`paid_accs` 与 fallback 路径）
  - [x] 补齐 `/v2` → `/console` 渠道校验兜底、多模态数组 `system` 搬运抢救（含 `400` 响应体缓存与并发槽释放）、assistant `<model_identity>` 与注入身份句清洗
- [x] **Phase 2：P1 稳定性与协议兼容补丁**（2026-12-21 已完成，`tests/test_phase2_p1.py` + `test_phase1_p0.py` 共 27/27 单测通过，已构建 `wb-proxy-local:e99ef47` / `latest` 部署至 Unraid `hub` 并实测通过）
  - [x] `429 + 6020`（`queue.waiting`）免罚不换号、`11101` 不支持内容直返 400（加入 `MODEL_SCOPED_ERROR_CODES`）
  - [x] 流式 `tool_calls` 空 `id` 保护（`StreamToolCallNormalizer` + `aggregate_stream` + `call_wb_` / `function` 补全）、120s 无有效 `data:` 事件空闲超时（`WB_STREAM_IDLE_TIMEOUT`）+ `SSEHeartbeat` 客户端断连即中止上游
  - [x] Anthropic / Responses 细节补齐（`top_k`、`strict`、`content_filter` → `incomplete`；经核查 `response.in_progress`、孤儿 `function_call_output`、interleaved thinking 原已具备）
  - [x] 保活防 429 节流（72h 提前量 / 14 天保底 / 无到期 24h 节流 / 1s 串行间隔 / `rt=` 短指纹日志）+ 连续 2 次 401 标「需重登」+ `WB_DEVICE_HEADERS` A/B 开关 + 扫码 state TTL 900s + 重登 `expected_uid` 锁定
  - [x] 核查保留现有 `11102` 模型级免罚与 `6004` 硬重置保护（`clear_error(keep_caps=True)` 已加单测防回归）；`11102` 定时后台复查留作后续可选增强
- [x] **Phase 3：裸模型名跨域均衡 + 第二层新特性（L2-1 ~ L2-4）+ P2 治理**
  - [x] R1 裸模型名跨域负载均衡（`cross_realm_mode`: `off` | `merge` | `cn_first`，默认 `off`，尊重 `/u/<ref>/`、Key 绑定、`?realm=`/`X-Realm` 与独占模型；`/v1/models` 合并去重）
  - [x] L2-1 活动故障补偿自动/一键领取（`compensation-status` / `claim-compensation` 无 `/v2` 前缀，手动端点 + 默认开启定时巡检自动领）
  - [x] L2-2 国际版地区完善 + Trial 加油包激活（`wb_region.py` + 登录入池钩子 + `/accounts/region/*` & `/accounts/trial/claim` 幂等码 `14051`）
  - [x] L2-3 账号级 `skip_tasks` 开关（与 `tasksEnabled` 双向兼容，关闭任务不阻塞 API 转发与 Token 保活）
  - [x] L2-4 按需开启的 Trace Tap 轨迹抓包回放（`wb_tap.py` 默认关闭零开销 + 脱敏 + 双视角 + Diff + 单文件 HTML 导出 + 面板「轨迹」页签）
  - [x] P2：`usage.jsonl` 轮转压缩清理（`wb_usage_gov.py` + `wb_usage_io.py`）、成本账本每请求平均积分纠错 + 空闲加权（`wb_cost_ledger.py`）、`socks5://` vs `socks5h://` DNS 区分、热配指纹规则（`sanitize_extra_features` / `sanitize_extra_rewrites`）
- [ ] **Phase 4：按需评估追加项（L2-5 ~ L2-9）与剩余暂缓项**
  - [ ] 视使用体验决定是否引入 Watchdog、Playground、`/v1/tools/search`、IP CIDR/CORS 热配、Risk 预警中心与管理面作用域 Token（L2-5 ~ L2-9）
  - [ ] 按需评估仍暂缓的两项：慢号自动降权（`speedhealth`）与客户端余额兼容接口（`/v1/credits`、`/api/usage/token/`）
