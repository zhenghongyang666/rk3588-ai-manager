# RK3588 AI Manager

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-RK3588%20%7C%20RK3576-2f9e44)](#兼容性)
[![Docker](https://img.shields.io/badge/Deploy-Docker%20Compose-2496ED?logo=docker&logoColor=white)](#快速开始)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](#技术栈)

一个跑在 Rockchip RK3588 / RK3576 板子上的**单页 AI 管理面板**：实时看 NPU 三核负载、DDR 频率、
全部温度传感器和内存，管理 RKLLM 推理容器的启停与模型切换，并且可以在浏览器里直接编辑
`docker-compose.yml` / `.env` 并应用。

不依赖数据库，不需要 Grafana / Prometheus，一个容器 + 一个页面。

<!--
  截图：把图片放到 docs/images/dashboard.png 后，取消下面这行的注释
  ![面板截图](docs/images/dashboard.png)
-->

## 为什么做这个

RK3588 上跑本地大模型时，能用的观测量散落在好几个地方：NPU 负载在 `debugfs`、DDR 频率在
`devfreq`、温度有七八个 `thermal_zone`、推理服务是一个独立容器。想换模型得 `docker run`
改环境变量重启，想调配置得 SSH 上去 `vim`。

这个面板把这些收进一个页面：

| 你想要的 | 面板给的 |
| --- | --- |
| 知道 NPU 忙不忙 | 三核负载 + 频率 + 折线图 |
| 知道内存带宽够不够 | DDR 当前频率 / 最大频率 / governor / 带宽利用率 |
| 知道板子热不热 | **全部** thermal zone 的温度，按高低排序，超阈值变色 |
| 换模型不登 SSH | 下拉选 `.rkllm` 文件 → 切模型（自动等模型真正就绪） |
| 改配置不登 SSH | 网页里编辑 compose / .env，校验后保存，一键应用 |

## 功能特性

**监控**

- NPU：每个核心的负载、当前频率、60 点滚动折线图
- DDR：当前频率、最大/最小频率、调频策略（governor）、带宽利用率与折算 GB/s
- 温度：读取**全部** `thermal_zone`，按温度降序展示，60/75℃ 两档变色
- 内存：已用/总量、Swap、模型盘剩余空间
- CPU：基于 `/proc/stat` 差分的整机使用率

**RKLLM 管理**

- 启停 / 重启推理容器，查看最近 120 行日志
- 模型切换：列出模型目录下所有 `.rkllm`，切换时重建容器并**等模型真的能推理**才算成功
  （轮询 `/v1/models`，最多 180 秒），失败自动回滚到原模型
- 重建时完整继承原容器的设备、命名卷、网络模式、IPC/SHM、cap、ulimit、日志配置
- 进程被杀导致的"半切换"状态会在下次访问时自动归位

**配置编辑**

- 浏览器内查看/编辑 `docker-compose.yml` 与 `.env`
- 保存前校验：YAML 语法、顶层结构、`services` 非空；`.env` 校验 `KEY=VALUE`
- 写盘前自动备份（`.bak-时间戳`），原子替换，可一键恢复
- 「保存并应用」用一次性容器执行 `docker compose up -d`，面板重启后页面自动重连

**其他**

- 可选访问令牌（默认关闭，适合可信内网）
- 前端零构建：一个静态 HTML + ECharts CDN，改界面不用 `npm build`

## 快速开始

```bash
git clone https://github.com/<your-name>/rk3588-ai-manager.git
cd rk3588-ai-manager
bash scripts/install.sh
```

没有 git 的板子可以直接下载 ZIP 解压后执行同一个脚本。

脚本会：检查 docker / compose → 生成 `.env`（填好绝对路径）→ 构建 → 启动 → 等就绪 →
打印访问地址。重复执行即为升级，已有 `.env` 配置会保留。

安装完成后：

```
http://<板子IP>:9090/
```

### 前置条件

1. Rockchip BSP 系统（Ubuntu 20.04/22.04、Debian 11/12 均可），内核 5.10 或 6.x
2. Docker 20.10+ 与 compose v2
3. rknpu 驱动已加载（`/dev/rknpu` 或 `/sys/kernel/debug/rknpu` 存在其一）
4. 已有的 RKLLM 推理容器（默认名字 `rkllm-server`，可用 `RKLLM_CONTAINER` 改）
5. `.rkllm` 模型文件放在宿主机某个目录（默认 `/data/ai/models`）

> 只想要监控、不接 RKLLM 也能用：容器不存在时相关卡片显示 "not found"，其余功能正常。

## 数据从哪来

所有指标都来自内核暴露的只读文件，没有额外 agent，也不采集业务数据：

| 指标 | 来源 |
| --- | --- |
| NPU 各核负载 | `/sys/kernel/debug/rknpu/load` |
| NPU 频率 | `/sys/class/devfreq/fdab0000.npu/cur_freq` |
| DDR 频率 | `/sys/class/devfreq/dmc/{cur_freq,max_freq,min_freq}` |
| DDR 调频策略 | `/sys/class/devfreq/dmc/governor` |
| DDR 带宽利用率 | `/sys/class/devfreq/dmc/load` |
| 温度 | `/sys/class/thermal/thermal_zone*/{temp,type}` |
| CPU | `/proc/stat` |
| 内存 / Swap | `/proc/meminfo` |
| 模型盘用量 | `shutil.disk_usage(<模型目录>)` |

> **容器必须挂载整个 `/sys`，不能只挂 `/sys/class/...`**：
> `/sys/class/thermal/thermal_zone0` 是软链接，指向 `/sys/devices/...`；只挂子目录时
> 链接目标不在容器内，温度与 DDR 全部读不到。这是本项目最容易踩的坑，compose 里已处理。

## 配置

复制 `.env.example` 为 `.env` 后按需修改（`install.sh` 会自动做）。常用项：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MANAGER_PORT` | `9090` | 网页端口 |
| `MANAGER_TOKEN` | 空 | 访问令牌；留空 = 不鉴权 |
| `MODELS_HOST_DIR` | `/data/ai/models` | 宿主机模型目录，挂到容器 `/models`（只读） |
| `COMPOSE_HOST_DIR` | 空 | 宿主机项目绝对路径，网页"应用配置"必需 |
| `RKLLM_CONTAINER` | `rkllm-server` | 被管理的推理容器名 |
| `RKLLM_PORT` | `8080` | RKLLM 服务端口 |
| `RKLLM_BASE_URL` | 空 | 留空自动探测 |
| `RKLLM_API_KEY` | 空 | RKLLM 若校验 Key 时填写 |
| `DDR_BUS_BITS` | `32` | DDR 位宽，只影响 GB/s 换算 |
| `COMPOSE_CLI_IMAGE` | `docker:27-cli` | 执行 compose 的一次性镜像 |

完整说明见 [docs/configuration.md](docs/configuration.md)。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 存活探针，返回版本与鉴权状态 |
| GET | `/api/system` | CPU / 内存 / Swap / 磁盘 / 全部温度 |
| GET | `/api/npu` | NPU 各核负载与频率 |
| GET | `/api/memory` | DDR 频率、governor、利用率、折算带宽 |
| GET | `/api/models` | 模型目录下的 `.rkllm` 列表 |
| GET | `/api/rkllm` | 推理容器状态与当前模型 |
| GET | `/api/docker` | 全部容器列表 |
| POST | `/api/rkllm/switch` | 切换模型 `{"model": "xxx.rkllm"}` |
| POST | `/api/rkllm/action` | `{"action": "start\|stop\|restart"}` |
| GET | `/api/rkllm/logs` | 最近 120 行日志 |
| POST | `/api/rkllm/test` | 跑一轮对话，返回耗时与 token 速率 |
| GET | `/api/compose` | 配置编辑器元信息 |
| GET/POST | `/api/compose/content` | 读 / 写配置文件 |
| GET | `/api/compose/backups` | 备份列表 |
| POST | `/api/compose/restore` | 恢复备份 |
| POST | `/api/compose/apply` | 执行 `docker compose up -d` |

细节与 `curl` 示例见 [docs/api.md](docs/api.md)。

## ⚠️ 安全说明

这个面板为了管理容器，**挂载了 `/var/run/docker.sock`**——等价于宿主机 root 权限。
加上「无鉴权」是默认值，意味着同网段任何人都可以：

- 切换模型、停止任意被管理的容器
- 编辑 `docker-compose.yml` 并重启服务
- 借 docker socket 进一步提权

因此：

1. **只在可信内网使用**，不要把 9090 端口映射到公网
2. 需要跨网段访问时，务必设置 `MANAGER_TOKEN`，并在前面加反向代理与 HTTPS
3. 更进一步可以去掉「配置编辑」能力：删掉 compose 里的 `/compose` 挂载即可，其余功能不受影响

发现安全问题请见 [SECURITY.md](SECURITY.md)。

## 已知限制

- **仅 RK3588 / RK3576**：NPU 路径（`rknpu`、`fdab0000.npu`）与 DMC 设备名是按这两颗 SoC 写的，
  其他 Rockchip 型号需要按实际 sysfs 路径调整
- **DDR 带宽是折算值**：利用率来自驱动，GB/s 是按 `时钟 × 2 × 位宽` 换算的理论值，
  实际可达通常是峰值 60–80%
- **单实例串行推理**：RKLLM 运行时非线程安全，并发靠多副本，不是靠单实例批处理
- **配置编辑器只允许两个文件**：`docker-compose.yml` 和 `.env`（白名单写死，防路径穿越）
- 面板自身在 compose 里，应用配置会重启它，页面会断几秒

## 目录结构

```
.
├── backend/
│   ├── main.py            # FastAPI 后端：指标采集、RKLLM 管理、配置编辑
│   └── index.html         # 单页前端（无构建步骤）
├── docs/
│   ├── api.md
│   ├── configuration.md
│   └── troubleshooting.md
├── scripts/
│   └── install.sh         # 一键安装 / 升级
├── tests/
│   └── smoke_test.py      # 解析逻辑冒烟测试（无需真实硬件）
├── docker-compose.yml
├── Dockerfile
└── .env.example
```

## 技术栈

- 后端：Python 3.12 + FastAPI + uvicorn + docker SDK + PyYAML
- 前端：原生 HTML/CSS/JS + ECharts（CDN），无打包
- 部署：单容器，`--workers 1`（CPU 差分与操作锁都在进程内）

## 开发与测试

```bash
# 起服务（首次会构建镜像）
docker compose up -d --build
docker compose logs -f

# 测试：语法检查 + 解析冒烟测试
python -m compileall -q backend tests
python tests/smoke_test.py
```

冒烟测试不依赖真实硬件：它把 `/host/...` 重定向到临时目录，用夹具数据跑真实的读取函数，
覆盖 `/proc/meminfo`、`rknpu/load`、`devfreq/dmc/*`、`thermal_zone*` 的解析与排序。

## 兼容性

| 项目 | 要求 |
| --- | --- |
| SoC | RK3588 / RK3588S / RK3576 |
| 内核 | 5.10 BSP（`/dev/rknpu`）或 6.x 主线（DRM accel） |
| 系统 | Ubuntu 20.04/22.04、Debian 11/12（arm64） |
| Docker | 20.10+，compose v2 |
| RKLLM | `rknn-llm` 运行时，模型为 `.rkllm` |

## 排错

温度不显示、DDR 不可用、切模型失败、应用配置报错等常见问题见
[docs/troubleshooting.md](docs/troubleshooting.md)。

## 贡献

欢迎提 Issue 和 PR，见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可

[MIT](LICENSE)。第三方组件（ECharts、FastAPI 等）遵循各自许可。
