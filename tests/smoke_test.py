"""sysfs / procfs 解析的冒烟测试（不需要真实硬件）。

做法：把 ``docker`` / ``fastapi`` / ``yaml`` 塞成假模块，再把 ``main.Path``
换成一个重定向器，把 ``/host/...`` 映射到临时目录 —— 这样
``read_memory`` / ``read_memory_bandwidth`` / ``read_npu`` / ``read_temperature``
走的是**真实代码路径**，只是数据来自夹具。

运行：

    python tests/smoke_test.py

退出码 0 = 全部断言通过。
"""

import json
import os
import pathlib
import sys
import tempfile
import types

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

TMP = pathlib.Path(tempfile.mkdtemp(prefix="rk3588-smoke-"))
REAL = pathlib.Path


def fixture(rel: str, content: str) -> None:
    path = TMP / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# ---- 夹具：按你板子上实际的文件格式造 ----
fixture("host/proc/meminfo", """MemTotal:        8000000 kB
MemFree:          800000 kB
MemAvailable:    3000000 kB
Buffers:          100000 kB
Cached:          1200000 kB
SwapTotal:       2000000 kB
SwapFree:        1500000 kB
""")

fixture("host/proc/stat", "cpu  100 0 50 800 10 0 0 0 0 0\n")

fixture("host/sys/kernel/debug/rknpu/load",
        "NPU load:  Core0: 12%, Core1:  0%, Core2:  5%,\n")

fixture("host/sys/class/devfreq/dmc/name", "dmc\n")
fixture("host/sys/class/devfreq/dmc/cur_freq", "2112000000\n")
fixture("host/sys/class/devfreq/dmc/max_freq", "2112000000\n")
fixture("host/sys/class/devfreq/dmc/min_freq", "528000000\n")
fixture("host/sys/class/devfreq/dmc/load", "45%@2112000000Hz\n")
fixture("host/sys/class/devfreq/dmc/governor", "dmc_ondemand\n")

fixture("host/sys/class/devfreq/fdab0000.npu/name", "fdab0000.npu\n")
fixture("host/sys/class/devfreq/fdab0000.npu/cur_freq", "1000000000\n")

fixture("host/sys/class/thermal/thermal_zone0/type", "soc-thermal\n")
fixture("host/sys/class/thermal/thermal_zone0/temp", "45000\n")
fixture("host/sys/class/thermal/thermal_zone1/type", "bigcore0-thermal\n")
fixture("host/sys/class/thermal/thermal_zone1/temp", "47000\n")

os.environ["MODELS_DIR"] = str(TMP / "models")
(TMP / "models").mkdir(parents=True, exist_ok=True)

# ---- 假模块 ----
docker_mod = types.ModuleType("docker")
docker_mod.from_env = lambda: None
docker_mod.errors = types.SimpleNamespace(NotFound=type("NotFound", (Exception,), {}))


class _Router:
    def __init__(self, *args, **kwargs):
        pass

    def get(self, *args, **kwargs):
        return lambda fn: fn

    def post(self, *args, **kwargs):
        return lambda fn: fn


class _App:
    def __init__(self, *args, **kwargs):
        pass

    def get(self, *args, **kwargs):
        return lambda fn: fn

    def include_router(self, *args, **kwargs):
        pass


class _HTTPException(Exception):
    def __init__(self, status_code=500, detail=""):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


fastapi_mod = types.ModuleType("fastapi")
fastapi_mod.APIRouter = _Router
fastapi_mod.Depends = lambda x: x
fastapi_mod.FastAPI = _App
fastapi_mod.HTTPException = _HTTPException
fastapi_mod.Request = object

responses_mod = types.ModuleType("fastapi.responses")
responses_mod.FileResponse = object

yaml_mod = types.ModuleType("yaml")
yaml_mod.safe_load = lambda text: {"services": {"x": {}}}
yaml_mod.YAMLError = Exception

sys.modules["docker"] = docker_mod
sys.modules["fastapi"] = fastapi_mod
sys.modules["fastapi.responses"] = responses_mod
sys.modules["yaml"] = yaml_mod

import main  # noqa: E402


# ---- 把 /host、/sys 重定向到夹具 ----
def redirect(raw):
    text = str(raw)
    for prefix in ("/host/", "/sys/", "/proc/"):
        if text.startswith(prefix):
            return REAL(str(TMP) + text)
    return REAL(text)


main.Path = redirect

# ---- 跑 ----
results = {
    "memory": main.read_memory(),
    "ddr": main.read_memory_bandwidth(),
    "npu": main.read_npu(),
    "temperature": main.read_temperature(),
    "model_ids": None,
}

print(json.dumps(results, ensure_ascii=False, indent=2))

# ---- 断言 ----
failures = []

mem = results["memory"]
if mem["total_gb"] != 7.63:
    failures.append(f"内存总量应为 7.63 GB，实际 {mem['total_gb']}")
if mem["used_gb"] != 4.77:
    failures.append(f"已用应为 4.77 GB，实际 {mem['used_gb']}")
if mem["swap_total_gb"] != 1.91:
    failures.append(f"Swap 总量应为 1.91 GB，实际 {mem['swap_total_gb']}")
if mem["swap_percent"] != 25.0:
    failures.append(f"Swap 使用率应为 25.0%，实际 {mem['swap_percent']}")

ddr = results["ddr"]
if not ddr["available"]:
    failures.append("DDR 应可用")
else:
    if ddr["freq_mhz"] != 2112:
        failures.append(f"DDR 频率应为 2112 MHz，实际 {ddr['freq_mhz']}")
    if ddr["utilization"] != 45.0:
        failures.append(f"DDR 利用率应为 45%，实际 {ddr['utilization']}")
    if ddr["governor"] != "dmc_ondemand":
        failures.append(f"governor 应为 dmc_ondemand，实际 {ddr['governor']}")
    if ddr["peak_gbs"] != 16.9:
        failures.append(f"峰值带宽应为 16.9 GB/s，实际 {ddr['peak_gbs']}")
    if ddr["current_gbs"] != 7.6:
        failures.append(f"当前带宽应为 7.6 GB/s，实际 {ddr['current_gbs']}")
    if ddr["max_freq_mhz"] != 2112:
        failures.append(f"最大频率应为 2112 MHz，实际 {ddr['max_freq_mhz']}")
    if ddr["min_freq_mhz"] != 528:
        failures.append(f"最小频率应为 528 MHz，实际 {ddr['min_freq_mhz']}")

npu = results["npu"]
loads = {item["core"]: item["load"] for item in npu["load"]}
if loads != {0: 12.0, 1: 0.0, 2: 5.0}:
    failures.append(f"NPU 各核负载解析错误：{loads}")
if npu["frequency_mhz"] != 1000:
    failures.append(f"NPU 频率应为 1000 MHz，实际 {npu['frequency_mhz']}")

temp = results["temperature"]
if len(temp) != 2:
    failures.append(f"应读到 2 个温度传感器，实际 {len(temp)}：{temp}")
elif temp[0]["temp"] != 47.0 or temp[0]["name"] != "bigcore0-thermal":
    failures.append(f"温度应按从高到低排序，首项应为 bigcore0-thermal 47.0，实际 {temp[0]}")

print("\n=== 断言 ===")
if failures:
    for item in failures:
        print(f"[FAIL] {item}")
    raise SystemExit(1)
print("[ok]   内存 / Swap / DDR / governor / NPU / 温度 全部符合预期")
