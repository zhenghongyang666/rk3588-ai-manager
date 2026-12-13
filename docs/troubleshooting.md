# 常见问题

## 温度显示 `--`，或「温度传感器（全部）」是空的

**九成是 `/sys` 挂载方式不对。** `/sys/class/thermal/thermal_zone0` 是软链接：

```
/sys/class/thermal/thermal_zone0 -> ../../devices/virtual/thermal/thermal_zone0
```

只挂 `/sys/class/thermal` 时，链接目标 `/sys/devices/...` 不在容器内，`temp` 读不到，
列表恒为空。同理 `/sys/class/devfreq/dmc` 也会失效——表现就是"DDR 带宽不可用"。

compose 里应当是整树挂载：

```yaml
volumes:
  - /sys:/host/sys:ro
```

验证：

```bash
docker exec rk3588-ai-manager ls -l /host/sys/class/thermal/ | head -3
docker exec rk3588-ai-manager cat /host/sys/class/thermal/thermal_zone0/temp
```

第二条能打出类似 `45000` 的数字就说明通了（单位是毫摄氏度）。

如果仍然为空，看宿主上是否真的暴露了温度：

```bash
for z in /sys/class/thermal/thermal_zone*; do
  echo "$(cat $z/type 2>/dev/null) = $(cat $z/temp 2>/dev/null)"
done
```

## DDR 显示「不可用」，或只有频率没有利用率

先确认内核有没有 DMC devfreq：

```bash
ls /sys/class/devfreq/
cat /sys/class/devfreq/dmc/load
cat /sys/class/devfreq/dmc/governor
```

- `dmc` 目录不存在 → 这个内核没开 DMC devfreq，换 BSP 内核或放弃利用率
- `load` 不存在 → 部分 BSP 不导出该文件，频率仍然可用
- `load` 存在但面板读不到 → 回到上一条，检查 `/sys` 是否整树挂载

`load` 的格式各内核不一，面板同时兼容 `12%` 与 `45%@2112000000Hz`。若是别的写法，
把 `cat` 的输出贴到 Issue 里。

## GB/s 数字看起来不对

那是**理论换算值**：`时钟 × 2（DDR 双沿）× 位宽 ÷ 8`。位宽默认 32 bit，
如果板子是 64 bit 内存总线，在 `.env` 里设 `DDR_BUS_BITS=64`。

注意：利用率本身是驱动实测，位宽只影响 GB/s 那个派生数字。

## 切模型失败：提示「新模型在 180 秒内未就绪，已回滚」

几种常见原因：

1. **模型文件本身有问题**：`.rkllm` 与板端 rknn-llm 版本不匹配
2. **内存不够**：RK3588 共享 LPDDR，模型太大加载会失败
3. **模型路径约定不一致**：面板通过 `RKLLM_MODEL_PATH` 环境变量传模型名。如果你的
   rkllm 镜像读的是别的变量名，容器会起来但加载的还是老模型。改
   `backend/main.py` 里的 `_env_with_model()` 即可

看容器日志定位：

```bash
docker logs --tail 100 rkllm-server
```

回滚是对的行为：失败后面板会把原来的容器改回正式名并启动，不会留一个坏掉的环境。

## 点「应用配置」报「未配置 COMPOSE_HOST_DIR」

`COMPOSE_HOST_DIR` 必须是**宿主机上的绝对路径**，相对路径会被后端忽略（否则 docker 可能
在别处创建目录）。`scripts/install.sh` 会自动填好；手动部署时：

```bash
COMPOSE_HOST_DIR=/home/zhy/soft/rk3588-ai-manager
```

## 应用配置后停在「正在应用，等待面板重启…」

面板自身在 compose 里，应用时会重建自己，所以会断几秒。若 120 秒还没回来：

```bash
docker ps -a | grep rk3588-ai-manager
docker compose logs --tail 100
```

常见原因：新的 compose 写错了端口冲突、或者镜像构建失败。备份就在同目录的
`docker-compose.yml.bak-时间戳`，直接覆盖回去再 `docker compose up -d` 即可。

## 首次点应用很慢

第一次会拉取 `docker:27-cli` 镜像（约 50 MB）。离线环境可以：

```bash
docker pull docker:27-cli          # 网络可用时先拉
# 或者改用本地已有的带 compose 插件的镜像
COMPOSE_CLI_IMAGE=<你的镜像>
```

## 面板能打开，但所有数据都是 `--`

检查容器内的挂载：

```bash
docker exec rk3588-ai-manager ls /host/sys/class/thermal 2>&1 | head
docker exec rk3588-ai-manager cat /host/proc/meminfo | head -3
```

如果 `/host/...` 下是空的，说明 compose 里的 `volumes` 没生效——确认你是用
`docker compose up -d` 启动，而不是手工 `docker run`。

## CPU 使用率一直是 0

CPU 使用率靠两次采样差分计算，进程启动后第一次请求必然返回 0，之后 2 秒刷新一次才有值。
如果一直是 0，确认 `/host/proc/stat` 可读。

## 想换端口 / 改绑定地址

`.env` 里改 `MANAGER_PORT`，或在 compose 里把 `ports` 改成 `"<内网IP>:9090:9090"`，
然后 `docker compose up -d`。
