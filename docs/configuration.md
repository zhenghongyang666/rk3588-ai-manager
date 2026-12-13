# 配置说明

配置分两层：`.env`（compose 变量，也决定容器环境）与 `docker-compose.yml`（服务定义）。
改完 `.env` 后需要 `docker compose up -d` 让容器重建，否则环境变量不生效。

## `.env`

从 `.env.example` 复制。`scripts/install.sh` 会自动生成并把 `COMPOSE_HOST_DIR` 填成真实路径。

### 访问与鉴权

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MANAGER_PORT` | `9090` | 宿主机上的网页端口 |
| `MANAGER_TOKEN` | 空 | 访问令牌。留空 = 不鉴权；设置后页面需带 `?token=...` |
| `TZ` | `Asia/Shanghai` | 容器时区，影响日志时间戳 |

### 目录

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MODELS_HOST_DIR` | `/data/ai/models` | 宿主机模型目录，挂到容器 `/models`（**只读**） |
| `COMPOSE_HOST_DIR` | 空 | 宿主机上本项目的绝对路径。网页"应用配置"用它做 bind mount；留空则只能保存不能应用 |

`COMPOSE_HOST_DIR` 必须是绝对路径。传相对路径时后端会忽略并打一条 warning，因为 docker
的 bind 源不支持相对路径，失败信息会很难懂。

### RKLLM

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `RKLLM_CONTAINER` | `rkllm-server` | 被管理的推理容器名 |
| `RKLLM_PORT` | `8080` | RKLLM 服务在宿主机上发布的端口 |
| `RKLLM_BASE_URL` | 空 | RKLLM 接口根地址。留空时自动探测：`host.docker.internal` → `172.17.0.1` → `127.0.0.1` |
| `RKLLM_API_KEY` | 空 | RKLLM 服务端若校验 API Key，填在这里；留空则不发 `Authorization` 头 |

**为什么需要自动探测**：容器内的 `127.0.0.1` 指的是容器自己，够不到宿主机上发布的 8080。
`host.docker.internal` 依赖 compose 里的 `extra_hosts: host-gateway`（Docker 20.10+）。

如果 RKLLM 和面板在**同一个 compose 网络**里，直接填容器名更快：
`RKLLM_BASE_URL=http://rkllm-server:8080`。

### 指标

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DDR_BUS_BITS` | `32` | DDR 总线位宽（32 或 64）。只影响 GB/s 的换算，不影响利用率百分比 |

RK3588 常见 LPDDR4x/5 单通道 32 bit。设错了带宽数字会整体偏大或偏小，利用率不受影响。

### 应用配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `COMPOSE_CLI_IMAGE` | `docker:27-cli` | 执行 `docker compose up -d` 的一次性容器镜像，必须自带 compose 插件 |

离线环境可以提前 `docker pull docker:27-cli`，或改成你本地已有的镜像。

## `docker-compose.yml`

### 挂载

| 宿主路径 | 容器路径 | 模式 | 用途 |
| --- | --- | --- | --- |
| `/sys` | `/host/sys` | ro | NPU 负载、DDR 频率、全部温度 |
| `/proc` | `/host/proc` | ro | CPU、内存、Swap |
| `${MODELS_HOST_DIR}` | `/models` | ro | 模型列表与磁盘用量 |
| `${COMPOSE_HOST_DIR}` | `/compose` | rw | 网页编辑配置 |
| `/var/run/docker.sock` | 同名 | rw | 管理容器 |

**`/sys` 必须整树挂载**，不能拆成 `/sys/class/thermal`、`/sys/class/devfreq`。
原因见 [troubleshooting.md](troubleshooting.md#温度显示---或温度传感器全部是空的)：
`/sys/class/*` 下的条目是软链接，指向 `/sys/devices/...`。

### 端口

```yaml
ports:
  - "${MANAGER_PORT:-9090}:9090"
```

容器内固定监听 9090。想只绑内网地址就写成 `"192.168.88.119:9090:9090"`。

### 健康检查

```yaml
test: ["CMD-SHELL", "python -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:9090/', timeout=3)\""]
```

探的是 `/`（静态页，不要求令牌），不是 `/api/health`，这样开了令牌也不会误判不健康。

## 常见修改

### 换端口

```bash
sed -i 's/^MANAGER_PORT=.*/MANAGER_PORT=8080/' .env
docker compose up -d
```

### 只绑内网

```yaml
ports:
  - "192.168.88.119:9090:9090"
```

### 开启令牌

```bash
TOKEN="$(head -c 16 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
sed -i "s/^MANAGER_TOKEN=.*/MANAGER_TOKEN=$TOKEN/" .env
docker compose up -d
echo "http://$(hostname -I | awk '{print $1}'):9090/?token=$TOKEN"
```

### 关闭配置编辑能力

删掉 compose 里的这一行即可：

```yaml
# - ${COMPOSE_HOST_DIR:-.}:/compose
```

监控与模型切换不受影响，只是网页里的配置编辑会报错。

### 换模型目录

```bash
sed -i 's#^MODELS_HOST_DIR=.*#MODELS_HOST_DIR=/mnt/nvme/models#' .env
docker compose up -d
```

## 关于 `.env` 与面板互相影响

面板能编辑 `.env`，而这个文件同时决定 compose 的变量替换。所以：

- 在网页里改了 `.env` 之后，**必须点"保存并应用"**才会生效
- 如果改了 `COMPOSE_HOST_DIR`，应用后容器的 `/compose` 挂载点会指向新目录
- `MANAGER_PORT` 改完应用后，面板会换端口，旧地址打不开——用新端口访问
