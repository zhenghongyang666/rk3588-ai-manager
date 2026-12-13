# API 参考

所有接口都在 `/api` 前缀下。若设置了 `MANAGER_TOKEN`，需要带请求头 `X-Token: <token>`
或查询参数 `?token=<token>`；未设置时无需认证。

响应均为 JSON。出错时返回 `{"detail": "..."}`，状态码 `400/404/409/500`。

## 健康检查

```bash
curl -s http://127.0.0.1:9090/api/health
```

```json
{
  "status": "ok",
  "version": "4.2",
  "hostname": "rk3588",
  "auth_required": false,
  "rkllm_base_url": "http://host.docker.internal:8080",
  "time": 1765540000.0
}
```

`auth_required` 与 `rkllm_base_url` 是排查问题的第一手信息：前者告诉你是否启用了令牌，
后者告诉你面板实际用哪个地址访问 RKLLM。

## 系统指标

```bash
curl -s http://127.0.0.1:9090/api/system
```

```json
{
  "hostname": "rk3588",
  "cpu": 12.3,
  "memory": {
    "total_gb": 7.63, "used_gb": 4.77, "free_gb": 2.86, "percent": 62.5,
    "swap_total_gb": 1.91, "swap_used_gb": 0.48, "swap_free_gb": 1.43, "swap_percent": 25.0
  },
  "disk": { "total_gb": 116.0, "used_gb": 48.2, "free_gb": 67.8, "percent": 41.6 },
  "temperature": [
    { "name": "bigcore0-thermal", "temp": 47.0, "zone": "thermal_zone1" },
    { "name": "soc-thermal", "temp": 45.0, "zone": "thermal_zone0" }
  ],
  "time": 1765540000.0
}
```

- `cpu` 是两次采样差分，进程启动后第一次请求返回 `0.0`
- `temperature` **按温度降序**，首项即最热；`zone` 是 `thermal_zoneN` 的编号
- `disk` 统计的是模型目录所在分区

## NPU

```bash
curl -s http://127.0.0.1:9090/api/npu
```

```json
{
  "available": true,
  "load": [
    { "core": 0, "load": 12.0 },
    { "core": 1, "load": 0.0 },
    { "core": 2, "load": 5.0 }
  ],
  "frequency": 1000000000,
  "frequency_mhz": 1000
}
```

`available=false` 表示 debugfs 读不到（未挂载或无权限），此时前端显示 `--` 而非 0%。

## 内存 / DDR

```bash
curl -s http://127.0.0.1:9090/api/memory
```

```json
{
  "available": true,
  "device": "dmc",
  "utilization": 45.0,
  "freq_mhz": 2112,
  "max_freq_mhz": 2112,
  "min_freq_mhz": 528,
  "governor": "dmc_ondemand",
  "bus_bits": 32,
  "peak_gbs": 16.9,
  "current_gbs": 7.6,
  "note": "利用率为驱动实测；带宽为按位宽折算的理论值"
}
```

- `utilization` 来自 `dmc/load`，可能为 `null`（内核不导出）
- `peak_gbs` / `current_gbs` 是按 `DDR_BUS_BITS` 折算的理论值
- `available=false` 时返回 `reason` 字段说明原因

## 模型

```bash
curl -s http://127.0.0.1:9090/api/models
```

```json
[{ "name": "qwen2.5-1.5b-int4.rkllm", "size": 1073741824, "size_gb": 1.0, "type": "RKLLM" }]
```

## RKLLM

```bash
curl -s http://127.0.0.1:9090/api/rkllm
```

```json
{
  "available": true,
  "container": "rkllm-server",
  "status": "running",
  "image": "llmpod/rkllm:1.2.0-rk3588",
  "model": "qwen2.5-1.5b-int4.rkllm",
  "base_url": "http://host.docker.internal:8080"
}
```

切换模型（阻塞，最多 180 秒；同一时刻只允许一个切换，冲突返回 409）：

```bash
curl -s -X POST http://127.0.0.1:9090/api/rkllm/switch \
  -H 'Content-Type: application/json' \
  -d '{"model": "qwen2.5-3b-int4.rkllm"}'
```

```json
{ "success": true, "model": "qwen2.5-3b-int4.rkllm", "status": "ready" }
```

`status: ready` 表示已经通过 `/v1/models` 探活，**真的能推理**。失败会回滚并返回 500。

启停 / 重启：

```bash
curl -s -X POST http://127.0.0.1:9090/api/rkllm/action \
  -H 'Content-Type: application/json' -d '{"action": "restart"}'
```

`action` 取值：`start` / `stop` / `restart`。`start` 与 `restart` 会等到就绪才返回。

日志：

```bash
curl -s http://127.0.0.1:9090/api/rkllm/logs
```

性能测试（同步调用 RKLLM 的 `/v1/chat/completions`，最多 180 秒）：

```bash
curl -s -X POST http://127.0.0.1:9090/api/rkllm/test
```

```json
{
  "success": true,
  "result": {
    "model": "qwen2.5-1.5b-int4.rkllm",
    "base_url": "http://host.docker.internal:8080",
    "elapsed": 3.214,
    "prompt_tokens": 12,
    "completion_tokens": 48,
    "total_tokens": 60,
    "tokens_per_second": 14.93,
    "estimated_tokens": false,
    "answer": "我是一个……"
  }
}
```

`estimated_tokens=true` 表示服务端没返回 `usage`，token 数按字符数估算。

## 容器

```bash
curl -s http://127.0.0.1:9090/api/docker
```

```json
[{ "name": "rk3588-ai-manager", "status": "running", "image": "rk3588-ai-manager:latest" }]
```

## 配置编辑器

元信息（可编辑文件、宿主机目录是否就绪、上次应用结果）：

```bash
curl -s http://127.0.0.1:9090/api/compose
```

```json
{
  "dir": "/compose",
  "host_dir_configured": true,
  "host_dir": "/home/zhy/soft/rk3588-ai-manager",
  "project_name": "rk3588-ai-manager",
  "cli_image": "docker:27-cli",
  "editable": ["docker-compose.yml", ".env"],
  "files": [{ "name": "docker-compose.yml", "exists": true, "size": 2103, "mtime": 1765540000 }],
  "apply": { "state": "idle", "message": "", "ts": 0.0 }
}
```

读取 / 写入：

```bash
curl -s 'http://127.0.0.1:9090/api/compose/content?name=docker-compose.yml'

curl -s -X POST http://127.0.0.1:9090/api/compose/content \
  -H 'Content-Type: application/json' \
  -d '{"name": "docker-compose.yml", "content": "services:\n  ...\n"}'
```

写入前会校验：`.yml` 走 YAML 语法 + 顶层映射 + `services` 非空；`.env` 校验每行 `KEY=VALUE`。
校验失败返回 400，**不会落盘**。写入前自动备份为 `<文件名>.bak-时间戳`。

备份与恢复：

```bash
curl -s 'http://127.0.0.1:9090/api/compose/backups?name=docker-compose.yml'

curl -s -X POST http://127.0.0.1:9090/api/compose/restore \
  -H 'Content-Type: application/json' \
  -d '{"name": "docker-compose.yml", "backup": "docker-compose.yml.bak-20261212-233000"}'
```

应用（异步；2 秒后真正执行，因为面板自身可能被重建）：

```bash
curl -s -X POST http://127.0.0.1:9090/api/compose/apply
```

```json
{ "scheduled": true, "image": "docker:27-cli" }
```

进度通过 `GET /api/compose` 的 `apply.state` 查看：`idle` / `running` / `ok` / `error`，
`message` 是 compose 输出或错误信息。
