# workbuddy2api-hub (`wb-proxy`) 本地维护与备份仓库

本目录是从 Unraid 服务器完整拷贝的 `workbuddy2api-hub`（容器名 `wb-proxy`）本地快照与后续维护基础。

## 源服务器信息

- **SSH 连接方式**：
  ```powershell
  ssh -F "<path/to/ssh-config>" <remote-host>
  ```
- **Compose 项目目录**：`<compose-dir>/`
- **持久化数据目录**：`<data-dir>/`
  - `accounts/` → 容器 `/app/accounts`
  - `usage/` → 容器 `/app/usage`
  - 匿名卷 `<volume-id>` → 容器 `/app/subbridge-data`（备份时为空）

## 当前部署镜像快照

- **容器名称**：`wb-proxy`（ID `<container-id>`）
- **镜像标签**：`wb-proxy-local:latest`
- **版本 / 提交**：`v2.1.3` / `5a95e48859930a0a68e6047025a39fd8142128ad`
- **镜像摘要**：`sha256:0e813e7e04988d63a0b4a8c3e27f42c626241b13865f1b084185256ffb12fe55`
- **基础镜像**：`python:3.11.18-alpine`（`linux/amd64`）
- **监听端口**：`8788:8788`
- **时区**：`Asia/Shanghai`
- **启动命令**：`python -m wb_proxy --host 0.0.0.0 --lan`

## 目录结构

```text
<workspace>/wb-proxy\
├── app\                  # 容器 /app 应用代码与运行资产（wb_*.py、dashboard.html、bin/、licenses/、catalog/）
├── data\                 # 宿主机持久化数据快照（accounts/、usage/ 及空的 subbridge-data/）
├── docs\                 # 维护审查文档（upstream-gap-analysis.md）
├── unraid-compose\       # Unraid Compose Manager 项目目录完整副本（已排除 .compose.lock）
├── image\                # 离线 Docker 镜像备份：workbuddy2api-hub-v2.1.3-5a95e488.tar.gz
├── metadata\             # inspect、history、diff、pip freeze 与 checksums.sha256
├── Dockerfile            # 按源镜像历史重建的 Dockerfile（保留 wb-tls-bridge 的 +x 权限）
├── requirements.txt      # 运行依赖（PyYAML==6.0.3）
├── .dockerignore         # 避免将 data/、image/、metadata/、unraid-compose/、app/catalog/ 打入镜像
├── .gitignore            # 避免敏感凭证与大体积备份误提交到 Git
└── README.md             # 本说明文档
```

## 安全提示

以下文件/目录包含真实账号凭证、实时 `API_KEY` 或大体积离线备份，已在 `.gitignore` 与 `.dockerignore` 中排除，切勿上传至公开仓库或直接暴露：

- `data/`（尤其是 `data/accounts/*.json`）
- `unraid-compose/compose.yaml`（含 `API_KEY`）
- `metadata/container-inspect.json`（`Config.Env` 含 `API_KEY`）
- `image/`（离线镜像归档）

## 维护文档

- [MEDIA_GUIDE.md](docs/MEDIA_GUIDE.md)：媒体与生视频 OpenAI 兼容接口调用指南（`/v1/media/models`、生图/改图、异步视频轮询、积分预估字段与安全限制）。
- [upstream-gap-analysis.md](docs/upstream-gap-analysis.md)：`wb-proxy v2.1.3` 与 `workbuddy2api + workbuddy-manager v2.12.8` 的全维度差距审查、Unraid 现场故障根因（签到 429 与 `no_healthy_account`）、第一/二层改动清单、暂缓项与分阶段路线图。
- [upstream-gap-analysis.md](docs/upstream-gap-analysis.md)：Phase 0 基线实测报告（`wb-proxy` 双区接口连通性、Token 分叉哈希比对、积分包裹 `CapacityUnit` 检查、三处重叠调度与自动更新报错根因）。

## 待关注事项

- `unraid-compose/last_result.json` 记录了 `2026-12-21T02:00:04-05:00` 的一次 `update` 操作失败（`exit_code: 1`）。
- `unraid-compose/last_cmd.log` 目前保留的是 `2026-12-07 03:01:13` 的 `up` 成功日志；后续维护时建议在 Unraid 上排查自动更新失败原因。

## 常用维护命令

### 1. 从离线备份恢复镜像
```bash
gzip -dc image/workbuddy2api-hub-v2.1.3-5a95e488.tar.gz | docker load
```

### 2. 在本地按当前 `app/` 重新构建镜像
```powershell
docker build --platform linux/amd64 -t workbuddy2api-hub:local .
```
（`Dockerfile` 已使用 `COPY --chmod=755` 确保 Windows 上构建时 `app/bin/wb-tls-bridge` 保持可执行权限。）

### 3. 对比 Unraid 当前线上文件校验值
```powershell
ssh -F "<path/to/ssh-config>" <remote-host> 'docker exec wb-proxy sh -c "cd /app && find wb_*.py dashboard.html bin licenses catalog -type f | sort | xargs sha256sum"'
```
将输出与 `metadata/checksums.sha256` 比对即可识别线上漂移。
