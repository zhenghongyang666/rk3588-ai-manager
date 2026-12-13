"""RK3588 AI Manager V3 —— 单文件管理面板（FastAPI）。

相对 V2 的改动（都在评审里点过）：
1. 修好 RKLLM API 的访问地址：不再硬编码 127.0.0.1（容器内那是它自己），
   改为按候选列表自动探测（host.docker.internal / 宿主网关 / 127.0.0.1），
   探测结果缓存，也可用 RKLLM_BASE_URL 直接指定。
2. 所有阻塞操作（切模型 / 启停 / 压测）改成同步 def，由 FastAPI 丢线程池，
   不再卡死事件循环——面板在切换期间仍然可刷新。
3. 重建容器改为「完整映射」：不仅搬 image/env/ports，还搬 devices、命名卷、
   网络模式、ipc/shm/cap/ulimit/log 配置；失败自动回滚；启动时自愈
   （正式容器不存在但有 backup 时自动归位）。
4. 最小权限：去掉 privileged，收窄只读挂载；新增 MANAGER_TOKEN 鉴权。
5. 切模型后按 HTTP 探活（/v1/models）确认「真的能推理」，而不是
   「容器 running」就报成功。
6. 磁盘统计改用 shutil.disk_usage，不再 fork 一个 df。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import docker
import yaml
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse

APP_VERSION = "4.2"

log = logging.getLogger("rk3588.manager")

MODELS_DIR = os.environ.get("MODELS_DIR", "/models")
RKLLM_CONTAINER = os.environ.get("RKLLM_CONTAINER", "rkllm-server")
RKLLM_PORT = int(os.environ.get("RKLLM_PORT", "8080"))
# 留空 = 不鉴权（仅建议在内网自用且确定没人碰 9090 时这么做）
MANAGER_TOKEN = os.environ.get("MANAGER_TOKEN", "").strip()
# 留空 = 自动探测（见 rkllm_base_url）
RKLLM_BASE_URL_ENV = os.environ.get("RKLLM_BASE_URL", "").strip()
# 可选：RKLLM 服务端若校验 API Key，在这里给；留空则不发 Authorization 头
RKLLM_API_KEY = os.environ.get("RKLLM_API_KEY", "").strip()

# ---- DDR 带宽估算参数 ----
# devfreq 报的是时钟频率，DDR 每时钟传两次（上下沿），所以数据率 = 时钟 × 2。
# 位宽取决于板子的内存颗粒与布线：RK3588 常见 32-bit（LPDDR4x/5 单通道方案），
# 少数板子是 64-bit。设错了只会让「峰值/当前带宽」这个换算值偏大或偏小，
# 不影响利用率百分比（那个是驱动自己算的）。
DDR_BUS_BITS = int(os.environ.get("DDR_BUS_BITS", "32"))

# ---- docker compose 配置编辑 ----
# 宿主持久化目录挂进容器的路径（只读挂载不够，编辑要写）
COMPOSE_DIR = Path(os.environ.get("COMPOSE_DIR", "/compose"))
# 宿主机上的真实路径：应用配置时要用它做 bind mount 的源。
# 必须是绝对路径——docker 的 bind 源不支持相对路径，传 "." 只会在运行期
# 报一个很难懂的错，所以这里直接判定为「未配置」。
COMPOSE_HOST_DIR = os.environ.get("COMPOSE_HOST_DIR", "").strip()
if COMPOSE_HOST_DIR and not os.path.isabs(COMPOSE_HOST_DIR):
    log.warning(
        "COMPOSE_HOST_DIR=%r 不是绝对路径，已忽略（网页「应用配置」将不可用）",
        COMPOSE_HOST_DIR,
    )
    COMPOSE_HOST_DIR = ""
# 用来执行 `docker compose up -d` 的临时容器镜像（需要自带 docker CLI）
COMPOSE_CLI_IMAGE = os.environ.get("COMPOSE_CLI_IMAGE", "docker:27-cli").strip()
# 允许在网页上编辑的文件白名单（防路径穿越，只认这两个名字）
EDITABLE_FILES = ("docker-compose.yml", ".env")
MAX_FILE_BYTES = 256 * 1024

# compose 项目名：默认取宿主机目录名（= 用户在宿主上 `docker compose` 时的默认项目名）。
# 不显式指定的话，临时容器里工作目录是 /work，compose 会把项目算成 "work"，
# 于是「应用」等于新建一整套容器，而不是重建现有那套。
COMPOSE_PROJECT_NAME = (
    os.environ.get("COMPOSE_PROJECT_NAME", "").strip()
    or (Path(COMPOSE_HOST_DIR).name if COMPOSE_HOST_DIR else "")
    or "rk3588-ai-manager"
)

docker_client = None
_prev_cpu = None
_base_url_cache: str | None = None
_base_url_ts: float = 0.0
# 切模型是「停旧 → 起新」的破坏性动作，并发进来会互相踩，用一把锁挡住
_switch_lock = threading.Lock()

app = FastAPI(title="RK3588 AI Manager V4")


# =========================================================
# 鉴权
# =========================================================


def require_token(request: Request) -> None:
    """校验访问令牌；MANAGER_TOKEN 为空时直接放行。

    令牌可以通过 ``X-Token`` 头或 ``?token=`` 查询参数提供——浏览器直接打开
    页面时没法加自定义头，所以首页用查询参数把令牌带进来，前端再存到
    localStorage，后续所有 fetch 走 ``X-Token``。
    """
    if not MANAGER_TOKEN:
        return
    supplied = (
        request.headers.get("x-token")
        or request.query_params.get("token")
        or ""
    ).strip()
    if supplied != MANAGER_TOKEN:
        raise HTTPException(status_code=401, detail="无效或缺失的访问令牌")


api = APIRouter(dependencies=[Depends(require_token)])


# =========================================================
# Docker
# =========================================================


def get_docker():
    """惰性创建 docker 客户端；daemon 不可用时返回 None。"""
    global docker_client
    if docker_client is None:
        try:
            docker_client = docker.from_env()
            docker_client.ping()
        except Exception as error:
            log.warning("Docker 不可用: %s", error)
            docker_client = None
    return docker_client


def ensure_rkllm_container():
    """取 rkllm-server；正式容器不存在但有 backup 时自动归位（自愈）。

    V2 的风险是：rename 之后、创建新容器之前进程被杀，就永久留下一个
    ``rkllm-server-backup-*`` 而正式容器不见了——此后所有操作都报「不存在」。
    这里在每次取容器前做一次归位，把这种半死状态拉回来。
    """
    client = get_docker()
    if client is None:
        return None
    try:
        return client.containers.get(RKLLM_CONTAINER)
    except docker.errors.NotFound:
        pass
    except Exception:
        return None

    try:
        backups = [
            c
            for c in client.containers.list(all=True)
            if c.name.startswith(RKLLM_CONTAINER + "-backup-")
        ]
    except Exception:
        return None
    if not backups:
        return None

    backups.sort(key=lambda c: c.name, reverse=True)
    candidate = backups[0]
    try:
        candidate.rename(RKLLM_CONTAINER)
        candidate.start()
        log.warning("检测到残留备份容器，已归位为 %s", RKLLM_CONTAINER)
        return candidate
    except Exception as error:
        log.error("备份容器归位失败: %s", error)
        return None


# =========================================================
# 系统指标
# =========================================================


def read_cpu() -> float:
    """读宿主 /proc/stat 算 CPU 使用率；首次调用返回 0。"""
    global _prev_cpu
    try:
        line = Path("/host/proc/stat").read_text().splitlines()[0]
        values = [int(x) for x in line.split()[1:]]
        idle_all = values[3] + values[4]
        total = sum(values[:8])
        current = (total, idle_all)

        if _prev_cpu is None:
            _prev_cpu = current
            return 0.0

        old_total, old_idle = _prev_cpu
        total_delta = total - old_total
        idle_delta = idle_all - old_idle
        _prev_cpu = current

        if total_delta <= 0:
            return 0.0
        usage = (1 - idle_delta / total_delta) * 100
        return round(max(0.0, min(100.0, usage)), 1)
    except Exception:
        return 0.0


def read_memory() -> dict:
    """读宿主 /proc/meminfo，含 Swap（等价于 ``free -h`` 的 Mem/Swap 两行）。

    口径与 ``free`` 一致：used = MemTotal − MemAvailable，Swap 用
    SwapTotal − SwapFree。ARM 板的 zram swap 很常见，单独列出来才能解释
    「内存显示用了 90% 但系统还活着」这种情况。
    """
    try:
        data = {}
        for line in Path("/host/proc/meminfo").read_text().splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            parts = value.strip().split()
            if parts:
                data[key] = int(parts[0])

        total = data.get("MemTotal", 0)
        available = data.get("MemAvailable", data.get("MemFree", 0))
        used = total - available

        swap_total = data.get("SwapTotal", 0)
        swap_free = data.get("SwapFree", 0)
        swap_used = max(0, swap_total - swap_free)

        return {
            "total_gb": round(total / 1024 / 1024, 2),
            "used_gb": round(used / 1024 / 1024, 2),
            "free_gb": round((total - used) / 1024 / 1024, 2),
            "percent": round(used / total * 100, 1) if total else 0,
            "swap_total_gb": round(swap_total / 1024 / 1024, 2),
            "swap_used_gb": round(swap_used / 1024 / 1024, 2),
            "swap_free_gb": round(swap_free / 1024 / 1024, 2),
            "swap_percent": round(swap_used / swap_total * 100, 1) if swap_total else 0,
        }
    except Exception:
        return {
            "total_gb": 0,
            "used_gb": 0,
            "free_gb": 0,
            "percent": 0,
            "swap_total_gb": 0,
            "swap_used_gb": 0,
            "swap_free_gb": 0,
            "swap_percent": 0,
        }


def read_disk() -> dict:
    """模型所在文件系统的用量。

    用 shutil 而不是 ``df``：不 fork 子进程、不用解析表格，也不会因为设备名
    过长换行而 IndexError。统计的是 /models 所在分区（模型盘），比整个根目录
    更贴合这个面板关心的事。
    """
    try:
        usage = shutil.disk_usage(MODELS_DIR)
        return {
            "total_gb": round(usage.total / 1024**3, 2),
            "used_gb": round(usage.used / 1024**3, 2),
            "free_gb": round(usage.free / 1024**3, 2),
            "percent": round(usage.used / usage.total * 100, 1) if usage.total else 0,
        }
    except Exception:
        return {}


_CORE_LOAD = re.compile(
    r"Core\s*(\d+)\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*%",
    re.IGNORECASE,
)


def read_npu() -> dict:
    """读 RKNPU 各核心负载与当前频率。

    debugfs 未挂载或驱动版本不导出 load 时 ``available=False``；前端据此
    显示「不可用」而不是误导性的 0%。
    """
    raw = ""
    tried = (
        "/host/sys/kernel/debug/rknpu/load",
        "/host/sys/kernel/debug/rknpu/load_rate",
    )
    for path in tried:
        try:
            p = Path(path)
            if p.exists():
                text = p.read_text().strip()
                if text:
                    raw = text
                    break
        except Exception:
            continue

    cores = [
        {"core": int(core), "load": float(value)}
        for core, value in _CORE_LOAD.findall(raw)
    ]
    cores.sort(key=lambda item: item["core"])

    frequency = 0
    for path in (
        "/host/sys/class/devfreq/fdab0000.npu/cur_freq",
        "/host/sys/devices/platform/fdab0000.npu/devfreq/fdab0000.npu/cur_freq",
    ):
        try:
            p = Path(path)
            if p.exists():
                frequency = int(p.read_text().strip())
                break
        except Exception:
            continue

    return {
        "available": bool(raw),
        "load": cores,
        "frequency": frequency,
        "frequency_mhz": round(frequency / 1_000_000) if frequency else 0,
    }


def read_temperature() -> list[dict]:
    """读**全部** thermal zone，按温度从高到低返回。

    注意一个很容易踩的坑：``/sys/class/thermal/thermal_zone0`` 是**软链接**，
    指向 ``/sys/devices/virtual/thermal/thermal_zone0``。容器只挂
    ``/sys/class/thermal`` 时链接目标不在容器内，``temp`` 读不到，于是列表
    恒为空、界面显示 ``--``。所以 compose 里必须挂整个 ``/sys``（只读）。

    过滤器只挡明显异常的读数（超量程、或毫摄氏度换算后仍不合理），不做
    "只保留 soc" 之类的取舍——这里要的就是把板子上所有传感器都列出来。
    """
    result: list[dict] = []
    thermal = Path("/host/sys/class/thermal")
    try:
        for zone in sorted(thermal.glob("thermal_zone*")):
            try:
                temp_file = zone / "temp"
                if not temp_file.exists():
                    continue
                raw = temp_file.read_text().strip()
                if not raw:
                    continue
                temp = int(raw)
                # 内核统一以毫摄氏度导出；个别驱动直接给摄氏度，按量级区分
                if abs(temp) > 1000:
                    temp = temp / 1000
                if not (-40 < temp < 150):
                    continue
                name = ""
                try:
                    name = (zone / "type").read_text().strip()
                except Exception:
                    pass
                result.append(
                    {
                        "name": name or zone.name,
                        "temp": round(float(temp), 1),
                        "zone": zone.name,
                    }
                )
            except Exception:
                continue
    except Exception:
        pass

    result.sort(key=lambda item: item["temp"], reverse=True)
    return result


# =========================================================
# 内存（DDR）带宽
# =========================================================

# Rockchip 的 dmc devfreq 里 load 文件常有多种写法：
#   "12%" / "12%@2112000000Hz" / "12 %@528000000Hz"
# 统一用正则抠百分比，避免按固定格式 split 出错。
_DEVFREQ_LOAD = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*%")


# 板子上实测存在的固定路径（``watch`` 里用的就是它）：直接命中比全量扫描稳
DDR_DEVFREQ_HINT = "/host/sys/class/devfreq/dmc"


def _read_text_attr(dev: Path, attr: str) -> str:
    """读 devfreq 设备的某个属性文本；读不到返回空串。"""
    try:
        return (dev / attr).read_text().strip()
    except Exception:
        return ""


def _scan_devfreq() -> list[tuple[Path, str]]:
    """扫描全部 devfreq 设备及其 name（``/sys/class/devfreq/<dev>/name``）。

    容器里挂的是宿主 ``/sys/class/devfreq``（compose 已挂），读到的是宿主侧数据。
    """
    base = Path("/host/sys/class/devfreq")
    devices: list[tuple[Path, str]] = []
    if not base.is_dir():
        return devices
    for dev in sorted(base.glob("*")):
        name = _read_text_attr(dev, "name") or dev.name
        devices.append((dev, name))
    return devices


def _devfreq_devices() -> list[tuple[Path, str]]:
    """优先返回 ``dmc`` 设备，其余 devfreq 设备按名字排在后面。

    已知路径直接命中（板子上就是 ``/sys/class/devfreq/dmc``）；重扫一遍是给
    内核改了设备名、或同一颗 DDR 换了挂载点的情况兜底。
    """
    devices: list[tuple[Path, str]] = []
    preferred = Path(DDR_DEVFREQ_HINT)
    if preferred.is_dir():
        devices.append((preferred, _read_text_attr(preferred, "name") or preferred.name))
    for dev, name in _scan_devfreq():
        if dev == preferred:
            continue
        devices.append((dev, name))
    return devices


def _read_ddr_utilization(dev: Path) -> float | None:
    """从 devfreq 设备的 ``load`` 读 DDR 利用率（%）。读不到返回 None。

    这个数是 Rockchip DMC 驱动基于 DDR 控制器计数算出来的**带宽占用率**，
    是这块板子上唯一能拿到的「内存带宽利用率」——ARM 侧没有通用的 PMU
    内存带宽事件，别指望有更精确的读数。
    """
    for candidate in ("load", "utilization", "busy"):
        text = _read_text_attr(dev, candidate)
        if not text:
            continue
        match = _DEVFREQ_LOAD.search(text)
        if match:
            value = float(match.group(1))
            return round(max(0.0, min(100.0, value)), 1)
    return None


def _read_devfreq_freq(dev: Path, attr: str) -> int:
    """读 devfreq 的某个频率属性（Hz）；读不到返回 0。"""
    text = _read_text_attr(dev, attr)
    try:
        return int(text)
    except (TypeError, ValueError):
        return 0


def _read_devfreq_cur_freq(dev: Path) -> int:
    """devfreq 当前频率（Hz）；读不到返回 0。"""
    return _read_devfreq_freq(dev, "cur_freq")


def read_memory_bandwidth() -> dict:
    """内存带宽：DDR 利用率 + 频率 + governor + 折算带宽（GB/s）。

    峰值带宽按 ``cur_freq × 2（双沿）× 位宽`` 折算，位宽取 ``DDR_BUS_BITS``
    （默认 32）。这是**理论换算**，实际可达通常是峰值的 60–80%；用它看趋势
    和「大头在哪」够用，别当压测数据。利用率本身是驱动给的实测值。
    """
    best: dict | None = None

    for dev, name in _devfreq_devices():
        lowered = name.lower()
        if "dmc" not in lowered and "ddr" not in lowered and "mem" not in lowered:
            continue
        utilization = _read_ddr_utilization(dev)
        freq = _read_devfreq_cur_freq(dev)
        if utilization is None and not freq:
            continue
        candidate = {
            "device": name,
            "path": str(dev),
            "utilization": utilization,
            "freq_hz": freq,
            "freq_mhz": round(freq / 1_000_000) if freq else 0,
            # devfreq 的调频上下限：界面上要显示「当前 / 最大」
            "max_freq_hz": _read_devfreq_freq(dev, "max_freq"),
            "min_freq_hz": _read_devfreq_freq(dev, "min_freq"),
            # DDR 调频策略：dmc_ondemand / performance / powersave / simple_ondemand
            "governor": _read_text_attr(dev, "governor"),
        }
        # 优先选既有利用率又有频率的设备
        if best is None or (
            candidate["utilization"] is not None and best["utilization"] is None
        ):
            best = candidate
        if best["utilization"] is not None and best["freq_hz"]:
            break

    if best is None:
        return {
            "available": False,
            "reason": "未找到 dmc/ddr 的 devfreq 设备（内核可能没开 DMC devfreq）",
            "bus_bits": DDR_BUS_BITS,
        }

    bus_bits = DDR_BUS_BITS
    peak_gbs = 0.0
    if best["freq_hz"]:
        # 双沿：数据率 = 时钟 × 2；总线字节 = 位宽 / 8
        peak_gbs = best["freq_hz"] * 2 * (bus_bits / 8) / 1e9

    utilization = best["utilization"]
    current_gbs = (
        round(peak_gbs * utilization / 100, 2)
        if (utilization is not None and peak_gbs)
        else 0.0
    )

    return {
        "available": True,
        "device": best["device"],
        "utilization": utilization,
        "freq_mhz": best["freq_mhz"],
        "max_freq_mhz": round(best["max_freq_hz"] / 1_000_000) if best["max_freq_hz"] else 0,
        "min_freq_mhz": round(best["min_freq_hz"] / 1_000_000) if best["min_freq_hz"] else 0,
        "governor": best["governor"],
        "bus_bits": bus_bits,
        "peak_gbs": round(peak_gbs, 2),
        "current_gbs": current_gbs,
        "note": "利用率为驱动实测；带宽为按位宽折算的理论值",
    }


# =========================================================
# 模型
# =========================================================


def read_models() -> list[dict]:
    """列出模型目录下的 .rkllm 文件。"""
    result: list[dict] = []
    root = Path(MODELS_DIR)
    if not root.exists():
        return result

    for p in sorted(root.iterdir()):
        if not p.is_file() or p.suffix.lower() != ".rkllm":
            continue
        try:
            size = p.stat().st_size
        except Exception:
            size = 0
        result.append(
            {
                "name": p.name,
                "size": size,
                "size_gb": round(size / 1024**3, 2),
                "type": "RKLLM",
            }
        )
    return result


# =========================================================
# RKLLM 访问地址
# =========================================================


def _base_url_candidates() -> list[str]:
    """按优先级给出候选地址。

    容器内 ``127.0.0.1`` 指的是容器自己，够不到宿主上发布的 8080——这是 V2
    性能测试打不通的根因。默认先试 ``host.docker.internal``（compose 里配了
    ``host-gateway`` 才可用），再试 docker0 网关，最后才试 127.0.0.1。
    """
    candidates: list[str] = []
    if RKLLM_BASE_URL_ENV:
        candidates.append(RKLLM_BASE_URL_ENV.rstrip("/"))
    candidates.append(f"http://host.docker.internal:{RKLLM_PORT}")
    candidates.append(f"http://172.17.0.1:{RKLLM_PORT}")
    candidates.append(f"http://127.0.0.1:{RKLLM_PORT}")
    # 去重保序
    seen: set[str] = set()
    return [c for c in candidates if not (c in seen or seen.add(c))]


def rkllm_base_url(force: bool = False, ttl: float = 30.0) -> str:
    """探测可用的 RKLLM API 根地址（带 TTL 缓存）。"""
    global _base_url_cache, _base_url_ts

    now = time.time()
    if not force and _base_url_cache and (now - _base_url_ts) < ttl:
        return _base_url_cache

    for url in _base_url_candidates():
        try:
            with urllib.request.urlopen(f"{url}/v1/models", timeout=2) as response:
                if response.status == 200:
                    _base_url_cache = url
                    _base_url_ts = now
                    return url
        except Exception:
            continue

    # 全都探不通：返回首选地址，让调用方报出明确的连接错误
    fallback = _base_url_candidates()[0]
    _base_url_cache = fallback
    _base_url_ts = now
    return fallback


def wait_rkllm_ready(timeout: int = 180) -> bool:
    """等 RKLLM 真正能服务（``/v1/models`` 200），而不是只等容器 running。

    模型加载动辄几十秒；V2 只等 status=running 就报「切换成功」，用户紧接着
    点性能测试必然撞到未就绪的服务。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        url = rkllm_base_url(force=True)
        try:
            with urllib.request.urlopen(f"{url}/v1/models", timeout=3) as response:
                if response.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


def api_model_ids() -> list[str]:
    """从服务端 ``/v1/models`` 取模型 id 列表；取不到返回空。"""
    try:
        url = rkllm_base_url()
        with urllib.request.urlopen(f"{url}/v1/models", timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))
        return [m.get("id") for m in data.get("data", []) if m.get("id")]
    except Exception:
        return []


# =========================================================
# RKLLM 状态
# =========================================================


def read_current_model() -> str:
    """读当前容器声明的模型文件名。"""
    c = ensure_rkllm_container()
    if c is None:
        return ""
    try:
        for item in c.attrs["Config"].get("Env") or []:
            if item.startswith("RKLLM_MODEL_PATH="):
                return item.split("=", 1)[1]
    except Exception:
        pass
    return ""


def read_rkllm() -> dict:
    c = ensure_rkllm_container()
    if c is None:
        return {
            "available": False,
            "container": RKLLM_CONTAINER,
            "status": "not found",
            "model": "",
            "base_url": rkllm_base_url(),
        }

    try:
        c.reload()
        config = c.attrs["Config"]
        model = ""
        for item in config.get("Env") or []:
            if item.startswith("RKLLM_MODEL_PATH="):
                model = item.split("=", 1)[1]
        return {
            "available": True,
            "container": RKLLM_CONTAINER,
            "status": c.status,
            "image": config.get("Image", ""),
            "model": model,
            "base_url": rkllm_base_url(),
        }
    except Exception as error:
        return {
            "available": False,
            "container": RKLLM_CONTAINER,
            "status": "error",
            "model": "",
            "base_url": rkllm_base_url(),
            "error": str(error),
        }


def read_docker() -> list[dict]:
    client = get_docker()
    if client is None:
        return []
    result: list[dict] = []
    try:
        for c in client.containers.list(all=True):
            image = ""
            try:
                image = c.image.tags[0] if c.image.tags else c.image.short_id
            except Exception:
                pass
            result.append({"name": c.name, "status": c.status, "image": image})
    except Exception:
        pass
    return result


# =========================================================
# 重建容器（完整映射 + 回滚 + 自愈）
# =========================================================


def _devices_from(host_config: dict) -> list[str]:
    """HostConfig.Devices（dict 列表）→ docker-py run() 的 "host:cont:perm" 列表。

    V2 完全没搬这个字段：用 ``--device /dev/rknpu`` 起的容器，切一次模型设备就
    没了，NPU 直接不可用。
    """
    devices: list[str] = []
    for item in host_config.get("Devices") or []:
        host = item.get("PathOnHost", "")
        container = item.get("PathInContainer", "")
        perm = item.get("CgroupPermissions", "rwm")
        if host and container:
            devices.append(f"{host}:{container}:{perm}")
    return devices


def _volumes_from(attrs: dict) -> list[str]:
    """收集 bind mounts 与**命名卷**。

    ``HostConfig.Binds`` 只包含 bind mount；命名卷在 ``Mounts`` 里。V2 只搬
    Binds，于是「模型目录是 named volume」时新容器里路径为空，起不来。
    """
    volumes: list[str] = list(attrs.get("HostConfig", {}).get("Binds") or [])
    for mount in attrs.get("Mounts") or []:
        if mount.get("Type") != "volume":
            continue
        name = mount.get("Name")
        destination = mount.get("Destination")
        if not (name and destination):
            continue
        mode = "rw" if mount.get("RW", True) else "ro"
        volumes.append(f"{name}:{destination}:{mode}")
    # 去重保序
    seen: set[str] = set()
    return [v for v in volumes if not (v in seen or seen.add(v))]


def _ports_from(host_config: dict) -> dict:
    """HostConfig.PortBindings → docker-py 的 {container_port: host_port}。"""
    ports: dict[str, int] = {}
    for container_port, mappings in (host_config.get("PortBindings") or {}).items():
        for mapping in mappings or []:
            host_port = mapping.get("HostPort")
            if host_port:
                try:
                    ports[container_port] = int(host_port)
                except ValueError:
                    pass
                break
    return ports


def _network_mode_from(host_config: dict) -> str:
    mode = (host_config.get("NetworkMode") or "bridge").strip()
    return "bridge" if mode in ("", "default") else mode


def _env_with_model(env: list[str], model_name: str) -> list[str]:
    updated: list[str] = []
    for item in env:
        if item.startswith("RKLLM_MODEL_PATH="):
            updated.append(f"RKLLM_MODEL_PATH={model_name}")
        else:
            updated.append(item)
    if not any(x.startswith("RKLLM_MODEL_PATH=") for x in updated):
        updated.append(f"RKLLM_MODEL_PATH={model_name}")
    return updated


def _build_run_kwargs(attrs: dict, model_name: str) -> dict:
    """把现有容器的 inspect 结果完整翻译成 create 参数。"""
    config = attrs.get("Config") or {}
    host_config = attrs.get("HostConfig") or {}
    network_mode = _network_mode_from(host_config)

    kwargs: dict = {
        "image": config.get("Image"),
        "name": RKLLM_CONTAINER,
        "command": config.get("Cmd"),
        "entrypoint": config.get("Entrypoint"),
        "environment": _env_with_model(config.get("Env") or [], model_name),
        "volumes": _volumes_from(attrs),
        "privileged": bool(host_config.get("Privileged", False)),
        "restart_policy": host_config.get("RestartPolicy") or {"Name": "unless-stopped"},
        "detach": True,
        "devices": _devices_from(host_config),
        "network_mode": network_mode,
    }

    # 逐个可选字段：有值才传，避免把 None 塞进 API 触发类型错误
    optional = {
        "runtime": host_config.get("Runtime"),
        "ipc_mode": host_config.get("IpcMode"),
        "shm_size": host_config.get("ShmSize"),
        "cap_add": host_config.get("CapAdd"),
        "group_add": host_config.get("GroupAdd"),
        "ulimits": host_config.get("Ulimits"),
        "log_config": host_config.get("LogConfig"),
        "mem_limit": host_config.get("Memory"),
    }
    for key, value in optional.items():
        if value:
            kwargs[key] = value

    # host 网络下端口由宿主独占，不能也不该再发布端口
    if network_mode != "host":
        ports = _ports_from(host_config)
        if ports:
            kwargs["ports"] = ports

    return kwargs


def _remove_old_backups(client) -> None:
    """清掉历史 backup 容器，只保留最近一次切换产生的那一个。

    V2 只在成功时删旧容器，失败路径的 backup 永远留着；反复失败会在板上
    堆一堆停止的容器慢慢吃磁盘。
    """
    try:
        candidates = [
            c
            for c in client.containers.list(all=True)
            if c.name.startswith(RKLLM_CONTAINER + "-backup-")
        ]
        candidates.sort(key=lambda c: c.name, reverse=True)
        for extra in candidates[1:]:
            try:
                extra.remove(force=True)
            except Exception:
                pass
    except Exception:
        pass


def recreate_rkllm(model_name: str) -> dict:
    """切换模型：停旧 → 起新（完整继承配置）→ 等就绪 → 清理旧容器。

    失败路径会把旧容器 rename 回正式名并 start，尽量不留下半死状态；即使进程
    在中间被杀，下次 ``ensure_rkllm_container`` 也会把 backup 归位。
    """
    model_name = os.path.basename(model_name)
    model_path = Path(MODELS_DIR) / model_name

    if not model_name or model_name.startswith("."):
        raise ValueError("模型名不合法")
    if not model_path.exists():
        raise FileNotFoundError(f"模型不存在：{model_name}")
    if model_path.suffix.lower() != ".rkllm":
        raise ValueError("只能选择 .rkllm 模型")

    client = get_docker()
    if client is None:
        raise RuntimeError("Docker 不可用")

    old = ensure_rkllm_container()
    if old is None:
        raise RuntimeError(f"{RKLLM_CONTAINER} 不存在")

    old.reload()
    attrs = old.attrs
    kwargs = _build_run_kwargs(attrs, model_name)

    # 先停旧容器：host 网络/固定端口场景下，不停旧的就起不了新的
    old.stop(timeout=20)
    backup_name = f"{RKLLM_CONTAINER}-backup-{int(time.time())}"
    old.rename(backup_name)

    try:
        new = client.containers.run(**kwargs)
    except Exception as error:
        # 创建就失败：直接把旧容器归位，不用等后面的清理逻辑
        try:
            old.rename(RKLLM_CONTAINER)
            old.start()
        except Exception:
            pass
        raise RuntimeError(f"新容器创建失败，已尝试恢复原模型：{error}") from error

    if not wait_rkllm_ready(timeout=180):
        # 起来了但一直没有就绪：判定切换失败，回滚
        try:
            new.remove(force=True)
        except Exception:
            pass
        try:
            old.rename(RKLLM_CONTAINER)
            old.start()
            wait_rkllm_ready(timeout=120)
        except Exception:
            pass
        raise RuntimeError("新模型在 180 秒内未就绪，已回滚到原模型")

    try:
        old.remove(force=True)
    except Exception:
        pass
    _remove_old_backups(client)

    return {"success": True, "model": model_name, "status": "ready"}


# =========================================================
# 控制 / 日志 / 压测
# =========================================================


def rkllm_action(action: str) -> dict:
    c = ensure_rkllm_container()
    if c is None:
        raise RuntimeError(f"{RKLLM_CONTAINER} 不存在")

    if action == "start":
        c.start()
        wait_rkllm_ready(timeout=180)
    elif action == "stop":
        c.stop(timeout=20)
    elif action == "restart":
        c.restart(timeout=20)
        wait_rkllm_ready(timeout=180)
    else:
        raise ValueError("未知操作")

    c.reload()
    return {"status": c.status}


def rkllm_logs() -> str:
    c = ensure_rkllm_container()
    if c is None:
        return ""
    try:
        return c.logs(tail=120).decode("utf-8", errors="replace")
    except Exception as error:
        return str(error)


def test_rkllm() -> dict:
    """跑一轮对话压测：总耗时、token 数、生成速度。

    模型 id 以服务端 ``/v1/models`` 为准（V2 猜的是 ``rkllm/<文件名>``，
    约定一变就 404）。
    """
    base = rkllm_base_url()
    current = read_current_model()
    model_id = ""

    ids = api_model_ids()
    if ids:
        for candidate in ids:
            if current and candidate.endswith(current):
                model_id = candidate
                break
        model_id = model_id or ids[0]
    if not model_id:
        model_id = f"rkllm/{current}" if current else "rkllm"

    payload = {
        "model": model_id,
        "messages": [
            {"role": "user", "content": "请用一句话介绍一下你自己。"}
        ],
        "temperature": 0.2,
        "max_tokens": 64,
        "stream": False,
    }

    headers = {"Content-Type": "application/json"}
    if RKLLM_API_KEY:
        headers["Authorization"] = f"Bearer {RKLLM_API_KEY}"

    request = urllib.request.Request(
        f"{base}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            body = response.read()
        elapsed = time.perf_counter() - started
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            detail = error.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise RuntimeError(f"RKLLM 返回 HTTP {error.code}：{detail}") from error
    except Exception as error:
        raise RuntimeError(f"连不上 RKLLM（{base}）：{error}") from error

    try:
        result = json.loads(body.decode("utf-8"))
    except Exception:
        result = {}

    usage = result.get("usage") or {}
    completion_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))

    answer = ""
    try:
        answer = result["choices"][0]["message"]["content"] or ""
    except Exception:
        pass

    # 服务端没给 usage 时按字符粗估，并标记 estimated，免得把估算当实测
    estimated = False
    if not completion_tokens and answer:
        completion_tokens = max(1, len(answer) // 2)
        estimated = True

    speed = completion_tokens / elapsed if completion_tokens and elapsed else 0.0

    return {
        "model": model_id,
        "base_url": base,
        "elapsed": round(elapsed, 3),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "tokens_per_second": round(speed, 3),
        "estimated_tokens": estimated,
        "answer": answer,
    }


# =========================================================
# docker compose 配置（查看 / 编辑 / 应用）
# =========================================================

_APPLY_STATE: dict = {"state": "idle", "message": "", "ts": 0.0}


def _safe_compose_path(name: str) -> Path:
    """把文件名收敛到白名单内的固定路径。

    只接受 ``docker-compose.yml`` 与 ``.env`` 两个名字，任何带路径分隔符、
    ``..`` 或不在白名单里的输入直接拒绝——这个接口能写文件，路径必须锁死。
    """
    if name not in EDITABLE_FILES:
        raise ValueError(f"不允许编辑该文件：{name}（可选：{'、'.join(EDITABLE_FILES)}）")
    return COMPOSE_DIR / name


def list_compose_files() -> list[dict]:
    files: list[dict] = []
    for name in EDITABLE_FILES:
        path = COMPOSE_DIR / name
        entry = {"name": name, "exists": path.exists(), "size": 0, "mtime": 0}
        if path.exists():
            try:
                stat = path.stat()
                entry["size"] = stat.st_size
                entry["mtime"] = int(stat.st_mtime)
            except Exception:
                pass
        files.append(entry)
    return files


def read_compose_file(name: str) -> dict:
    path = _safe_compose_path(name)
    if not path.exists():
        return {"name": name, "exists": False, "content": ""}
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as error:
        raise RuntimeError(f"读取失败：{error}") from error
    return {
        "name": name,
        "exists": True,
        "content": content,
        "size": len(content.encode("utf-8")),
        "mtime": int(path.stat().st_mtime),
    }


def _validate_env_text(text: str) -> None:
    """``.env`` 的轻量校验：每行非空非注释必须含 ``=``。"""
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise ValueError(f"第 {lineno} 行不是 KEY=VALUE 形式：{stripped[:40]}")


def _validate_compose_text(text: str) -> None:
    """YAML 语法 + 最小结构校验。

    只做「能不能被 compose 接受」的第一道闸：语法错误、顶层不是映射、没有
    services，这三类是手改配置最常见的破坏方式，拦在写盘前比等 compose 报错好。
    """
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ValueError(f"YAML 语法错误：{error}") from error
    if not isinstance(data, dict):
        raise ValueError("顶层必须是映射，例如 services: {...}")
    services = data.get("services")
    if not isinstance(services, dict) or not services:
        raise ValueError("缺少 services，或 services 为空")


def write_compose_file(name: str, content: str) -> dict:
    """校验 → 备份 → 原子写入。"""
    path = _safe_compose_path(name)

    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise ValueError(f"文件超过 {MAX_FILE_BYTES // 1024} KB，拒绝写入")

    if name.endswith((".yml", ".yaml")):
        _validate_compose_text(content)
    elif name == ".env":
        _validate_env_text(content)

    backup = ""
    if path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup_path = path.with_name(f"{name}.bak-{stamp}")
        try:
            backup_path.write_bytes(path.read_bytes())
            backup = backup_path.name
        except OSError as error:
            raise RuntimeError(f"备份失败，已中止写入：{error}") from error

    # 原子替换：写一半断电也不会留下半截配置
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)
    except OSError as error:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"写入失败：{error}") from error

    return {"name": name, "saved": True, "backup": backup}


def list_compose_backups(name: str) -> list[dict]:
    _safe_compose_path(name)
    backups: list[dict] = []
    try:
        for path in sorted(COMPOSE_DIR.glob(f"{name}.bak-*"), reverse=True):
            backups.append(
                {
                    "name": path.name,
                    "size": path.stat().st_size,
                    "mtime": int(path.stat().st_mtime),
                }
            )
    except OSError:
        pass
    return backups


def restore_compose_backup(name: str, backup: str) -> dict:
    _safe_compose_path(name)
    target = COMPOSE_DIR / backup
    # 备份名也必须落在本目录、且确实是该文件的备份，防止用 ../ 读任意文件
    if target.parent != COMPOSE_DIR or not backup.startswith(f"{name}.bak-"):
        raise ValueError("备份文件名不合法")
    if not target.exists():
        raise FileNotFoundError(f"备份不存在：{backup}")
    content = target.read_text(encoding="utf-8")
    return write_compose_file(name, content)


def _compose_apply_worker() -> None:
    """后台执行 ``docker compose up -d``。

    用一次性容器跑 compose CLI，而不是在本进程里调：manager 自己就定义在这份
    compose 里，应用配置会重建 manager 容器、把本进程杀掉——所以必须跑在独立
    容器里，本进程只负责发起。
    """
    _APPLY_STATE.update(state="running", message="", ts=time.time())
    time.sleep(2)  # 先把 HTTP 响应发出去，再动手
    try:
        client = get_docker()
        if client is None:
            raise RuntimeError("Docker 不可用")
        output = client.containers.run(
            COMPOSE_CLI_IMAGE,
            # -p 必须显式给：否则项目名会取容器内工作目录名 "work"，
            # 变成新建一套容器而不是重建现有的那套
            command=[
                "compose",
                "-p",
                COMPOSE_PROJECT_NAME,
                "-f",
                "/work/docker-compose.yml",
                "up",
                "-d",
                "--remove-orphans",
            ],
            entrypoint="docker",
            working_dir="/work",
            environment={"COMPOSE_PROJECT_NAME": COMPOSE_PROJECT_NAME},
            volumes={
                COMPOSE_HOST_DIR: {"bind": "/work", "mode": "rw"},
                "/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"},
            },
            remove=True,
            detach=False,
        )
        text = (output or b"").decode("utf-8", errors="replace")
        _APPLY_STATE.update(state="ok", message=text[-2000:], ts=time.time())
    except Exception as error:
        _APPLY_STATE.update(state="error", message=str(error)[-2000:], ts=time.time())


def compose_apply() -> dict:
    if not COMPOSE_HOST_DIR:
        raise RuntimeError(
            "未配置 COMPOSE_HOST_DIR（宿主机上的项目目录），无法执行 compose。"
            "请在 compose 里设置该环境变量后重启面板。"
        )
    if not (COMPOSE_DIR / "docker-compose.yml").exists():
        raise RuntimeError(f"{COMPOSE_DIR}/docker-compose.yml 不存在")
    if _APPLY_STATE.get("state") == "running":
        raise RuntimeError("上一次应用仍在进行")

    threading.Thread(target=_compose_apply_worker, daemon=True).start()
    return {"scheduled": True, "image": COMPOSE_CLI_IMAGE}


# =========================================================
# API
# =========================================================


@api.get("/health")
def api_health() -> dict:
    return {
        "status": "ok",
        "version": APP_VERSION,
        "hostname": socket.gethostname(),
        "auth_required": bool(MANAGER_TOKEN),
        "rkllm_base_url": rkllm_base_url(),
        "time": time.time(),
    }


@api.get("/system")
def api_system() -> dict:
    return {
        "hostname": socket.gethostname(),
        "cpu": read_cpu(),
        "memory": read_memory(),
        "disk": read_disk(),
        "temperature": read_temperature(),
        "time": time.time(),
    }


@api.get("/npu")
def api_npu() -> dict:
    return read_npu()


@api.get("/models")
def api_models() -> list[dict]:
    return read_models()


@api.get("/rkllm")
def api_rkllm() -> dict:
    return read_rkllm()


@api.get("/docker")
def api_docker() -> list[dict]:
    return read_docker()


@api.get("/memory")
def api_memory() -> dict:
    """内存（DDR）带宽利用率与折算带宽。"""
    return read_memory_bandwidth()


@api.get("/compose")
def api_compose() -> dict:
    """配置编辑器的元信息：可编辑文件、宿主机目录是否就绪、上次应用结果。"""
    return {
        "dir": str(COMPOSE_DIR),
        "host_dir_configured": bool(COMPOSE_HOST_DIR),
        "host_dir": COMPOSE_HOST_DIR,
        "project_name": COMPOSE_PROJECT_NAME,
        "cli_image": COMPOSE_CLI_IMAGE,
        "editable": list(EDITABLE_FILES),
        "files": list_compose_files(),
        "apply": _APPLY_STATE,
    }


@api.get("/compose/content")
def api_compose_content(name: str) -> dict:
    try:
        return read_compose_file(name)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@api.post("/compose/content")
def api_compose_save(data: dict) -> dict:
    name = str(data.get("name") or "")
    content = data.get("content")
    if not isinstance(content, str):
        raise HTTPException(status_code=400, detail="content 必须是字符串")
    try:
        return write_compose_file(name, content)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@api.get("/compose/backups")
def api_compose_backups(name: str) -> list[dict]:
    try:
        return list_compose_backups(name)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@api.post("/compose/restore")
def api_compose_restore(data: dict) -> dict:
    name = str(data.get("name") or "")
    backup = str(data.get("backup") or "")
    if not backup:
        raise HTTPException(status_code=400, detail="未指定备份文件")
    try:
        return restore_compose_backup(name, backup)
    except (ValueError, FileNotFoundError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@api.post("/compose/apply")
def api_compose_apply() -> dict:
    """保存后应用：后台起一次性容器执行 ``docker compose up -d``。

    注意：这份 compose 定义了 manager 自己，应用会重建本容器，当前页面会短暂
    断开——前端靠轮询 ``/api/health`` 判断是否回来。
    """
    try:
        return compose_apply()
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@api.post("/rkllm/switch")
def api_switch(data: dict) -> dict:
    """切模型。同步 def —— 由 FastAPI 丢线程池，不阻塞其它请求。"""
    model = str(data.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="没有指定模型")

    if not _switch_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="已有切换操作在进行，请稍候")

    try:
        return recreate_rkllm(model)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    finally:
        _switch_lock.release()


@api.post("/rkllm/action")
def api_rkllm_action(data: dict) -> dict:
    action = str(data.get("action") or "").strip()
    try:
        return {"success": True, "data": rkllm_action(action)}
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


@api.get("/rkllm/logs")
def api_rkllm_logs() -> dict:
    return {"logs": rkllm_logs()}


@api.post("/rkllm/test")
def api_rkllm_test() -> dict:
    try:
        return {"success": True, "result": test_rkllm()}
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error


app.include_router(api, prefix="/api")


# =========================================================
# 前端
# =========================================================

HTML_PATH = Path(__file__).parent / "index.html"


@app.get("/", response_class=FileResponse)
def index() -> FileResponse:
    """首页：静态 HTML（``backend/index.html``）。

    V3 把整页 HTML 内联在 Python 字符串里，改一行 UI 也要动后端文件；拆出来后
    界面调整只改这一个文件，后端保持可读。页面不带数据，所以不要求令牌。
    """
    return FileResponse(HTML_PATH, media_type="text/html")
