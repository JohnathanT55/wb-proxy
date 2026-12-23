# 日常维护与上游实时追踪指南

本指南用于指导自维护版 `wb-proxy` 的长期低成本运维：通过「外部参照仓库自动追踪 + 容器内置 Watchdog 直连感知」两套雷达，及时发现上游协议、风控、计费与模型变化，同时过滤掉无关的 UI/多容器架构噪音。

---

## 一、双雷达实时追踪机制

### 1. 外部参照雷达（GitHub Actions + 本地增量脚本）

本仓库以 `ithtelab/workbuddy-manager` 作为上游协议与风控适配的社区参照源，基线记录在 [docs/upstream-baseline.json](upstream-baseline.json)。

- **云端自动巡检（已配置）**：[.github/workflows/upstream-tracker.yml](../.github/workflows/upstream-tracker.yml)
  - 每天北京时间 **10:00** 自动运行（也支持在 GitHub Actions 页面随时点击 `Run workflow` 手动触发）。
  - 自动对比基线之后的新增 Release、Commit 与关键文件路径，按 **P0（协议/风控/计费核心）**、**P1（稳定性/兼容/任务建议看）**、**Low（UI/多容器差异可忽略）** 自动分级。
  - **零打扰去重**：只有出现新 Release 或命中 P0/P1 改动时，才会在本仓库自动创建或更新带 `upstream-sync` 标签的 Issue（GitHub 会发邮件提醒）；同一版本不会重复开单。
- **本机随时一键对比**：
  ```bash
  # 生成自上次基线以来的增量审查报告
  python scripts/check-upstream.py

  # 确认已评估或移植完成后，推进基线避免重复提醒
  python scripts/check-upstream.py --update-baseline
  ```
- **补充建议**：顺手在 `https://github.com/ithtelab/workbuddy-manager` 点右上角 **Watch → Custom → Releases**，即可在发版后分钟级收到 GitHub 原生邮件通知。

### 2. 内部直连雷达（容器内置 Watchdog + 运行期告警）

即使外部参照仓库滞后或停更，`wb-proxy` 自身也具备上游直连感知能力：

1. **开启面板 Watchdog（设置 → 上游改版监控）**：
   - 定时抓取目标页面/接口的结构指纹（自动去噪、逐跳防 SSRF），并在无领取副作用的前提下只读巡检官方活动故障补偿状态。
   - **同时支持勾选「追踪 GitHub 参照仓库新 Release」**（默认列表为 `ithtelab/workbuddy-manager`），一旦有新版本发布，直接通过你配置好的 **SMTP 邮件** 或 **QQ（AstrBot Webhook）** 推送提醒。
2. **关注运行期信号**：
   - **风险预警中心（`/accounts/risks`）**：实时持久化记录 `11140` 封禁、连续 2 次 401 需重登、频繁熔断等事件。
   - **Trace Tap 轨迹抓包**：平时默认关闭零开销；遇到异常 `11-128` 或客户端兼容问题时短开几分钟，对比客户端原始请求与网关实际发出的双视角报文即可定位。

---

## 二、日常运维节奏表（按频率分层）

| 节奏 | 触发方式 | 例行动作 |
| --- | --- | --- |
| **实时（事件驱动）** | 收到 `upstream-sync` Issue、Watchdog 告警或风险预警时 | ① 参照仓库有 P0/P1 协议改动 → 按下方映射表排查移植；<br>② 遇到 `11-128` 突增 → 先面板热配 `sanitize_extra_features` / `sanitize_extra_rewrites` 止血再分析；<br>③ 遇到 `/v3/config` `12403` → 先在面板 `identity_versions` 热升版本号验证，稳定后再改默认值；<br>④ 遇到 `11140` 封禁 → 立即停用该号，切勿换号硬撞；<br>⑤ 遇到「需重登」→ 面板原号扫码覆盖（自动校验 UID/区防误覆盖）。 |
| **每周（5 分钟快检）** | 周末扫一眼网页总览 | ① 核对账号积分是否出现异常暴涨（排查上游新增非对话 `CapacityUnit`）；<br>② 查看总览成功率与 **TTFB / TTFT**，若某区排队明显再按区微调 `account_max_concurrent_cn` / `account_max_concurrent_intl`；<br>③ 检查聊天模型列表是否混入新上线的生图/视频模型（有则补 `app/native_modalities.json`）。 |
| **每月（1 次例行养护）** | 月初或累积若干修复后 | ① 检查 `Dockerfile` 基础镜像小版本与 `requirements.txt`（仅 `PyYAML`）；<br>② 跑全量单元测试并确认 `usage.jsonl` 轮转归档正常；<br>③ 更新 `CHANGELOG.md`，在 GitHub 发布新版本 Release（如 `v2.2.1`），并重建生产容器。 |

---

## 三、7 大维护要点与代码快速定位表

收到上游变更通知后，按类别直接定位对应模块：

| 维护维度 | 关键症状 / 信号 | `wb-proxy` 对应文件 | 推荐处理顺序 |
| --- | --- | --- | --- |
| 1. 版本、UA 与设备指纹 | `/v3/config` 报 `12403`、客户端升版 | `app/wb_identity.py` | 先面板 `identity_versions` 热覆写验证，再更新默认值 |
| 2. 渠道校验与协议兼容 | `11-128`、`11101`、`6020`、流式断连、工具调用 | `app/wb_proxy.py`、`app/wb_compat.py` | 先热配清洗规则 / Trace Tap 取样，再写代码与单测 |
| 3. 计费口径、保活与风控 | `CapacityUnit` 异常、`12153`、401 误报、`11140` | `app/wb_accounts.py`、`app/wb_scheduler.py`、`app/wb_account_risk.py` | 修改逻辑并补充单元测试 |
| 4. 签到、任务与官方补偿 | 补偿活动上线、成长任务改版、国际 Trial | `app/wb_tasks.py`、`app/wb_region.py` | 确保无第二套程序抢跑同一批账号，再改代码验证 |
| 5. 模型目录与模态过滤 | 新多模态模型混入聊天列表、`11102` 不可用 | `app/native_modalities.json`、`app/wb_model_recovery.py` | 模态直接改 JSON，临时兜底可配 `model_fallback_map` |
| 6. 并发槽位与延迟治理 | `in_flight` 满载、TTFB/TTFT 升高、磁盘增长 | `app/wb_settings.py`、`app/wb_usage_gov.py` | 直接在面板调整分域并发与轮转阈值 |
| 7. 依赖安全与发布更新 | 基础镜像升级、面板检查更新 | `Dockerfile`、`CHANGELOG.md`、`app/wb_updates.py` | 跑通单测 → 打 Tag 发 Release → 面板自动识别新版 |

---

## 四、标准移植与发版 SOP

每次完成一轮上游修复或功能迭代后，按以下 5 步收尾：

1. **运行全量单元测试与前端脚本校验**：
   ```bash
   python -m unittest discover -s tests -p "test_*.py" -v
   ```
2. **更新文档与基线**：
   - 在 [CHANGELOG.md](../CHANGELOG.md) 追加本次面向用户的变更说明；
   - 如已消化参照仓库的新改动，执行 `python scripts/check-upstream.py --update-baseline` 推进基线；
   - 同步更新 `app/wb_proxy.py` 的 `BASE_VERSION` 与 `Dockerfile` 的 `WB_VERSION`。
3. **规范提交并推送**：
   - Commit 标题遵循 Conventional Commits 且不超过 50 字符，细节写在正文。
   - 推送前确认无任何真实密钥、`data/` 或私有主机路径进入暂存区。
4. **发布 GitHub Release**：
   ```bash
   git tag -a v2.2.x -m "Release v2.2.x"
   git push origin v2.2.x
   gh release create v2.2.x --title "v2.2.x" --notes-file release-notes.md
   ```
   发布后，面板「设置 → 检查更新」将自动识别到新版本。
5. **更新生产容器并验活**：
   - 使用参数化的 [scripts/deploy-hub.ps1](../scripts/deploy-hub.ps1)（或服务器 `docker compose up -d --build`）重建容器，确认 `data/accounts` 与 `data/usage` 持久化挂载保持不变；
   - 访问 `/health` 与面板总览确认全部账号状态正常。
