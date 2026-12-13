"""compose 与前端文件的结构检查（无第三方依赖，CI 与本地都能跑）。

主要目的是防止回归：`/sys` 若被改回逐个子目录挂载，温度和 DDR 会静默失效，
而这类问题在 CI 里用肉眼是看不出来的。
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
failures: list[str] = []


def check(condition: bool, message: str) -> None:
    print(f"[{'ok' if condition else 'FAIL'}]   {message}")
    if not condition:
        failures.append(message)


compose_path = ROOT / "docker-compose.yml"
compose = compose_path.read_text(encoding="utf-8") if compose_path.exists() else ""

check(bool(compose), "docker-compose.yml 存在且非空")
check("services:" in compose, "compose 含 services 段")
check("rk3588-ai-manager" in compose, "compose 含 rk3588-ai-manager 服务")
check(
    "/sys:/host/sys:ro" in compose,
    "/sys 整树只读挂载（拆成子目录会导致温度/DDR 读不到）",
)
check("/var/run/docker.sock" in compose, "挂载了 docker.sock")
check("/host/proc:ro" in compose, "挂载了 /proc")
check("/models:ro" in compose, "模型目录为只读挂载")
check("extra_hosts" in compose, "配置了 host.docker.internal")

# 拆开挂载子目录是历史 bug，明确禁止
for bad in ("/sys/class/thermal:", "/sys/class/devfreq:"):
    check(bad not in compose, f"没有把 {bad[:-1]} 单独挂载")

html_path = ROOT / "backend" / "index.html"
html = html_path.read_text(encoding="utf-8") if html_path.exists() else ""

check(bool(html), "backend/index.html 存在且非空")
check(html.lstrip().startswith("<!DOCTYPE html>"), "index.html 以 DOCTYPE 开头")
check(html.rstrip().endswith("</html>"), "index.html 以 </html> 结尾")

for element_id in ("npuChart", "tempList", "ddr", "configEditor", "banner"):
    check(f'id="{element_id}"' in html, f"index.html 含 #{element_id}")

# div 配对：粗查，但足以发现大段标签被误删
opens = len(re.findall(r"<div\b", html))
closes = len(re.findall(r"</div>", html))
check(opens == closes, f"<div> 与 </div> 配对（{opens} / {closes}）")

# JS 里引用的 id 必须都有定义
defined = set(re.findall(r'id="([A-Za-z0-9_-]+)"', html))
referenced = set(re.findall(r"getElementById\(\s*'([A-Za-z0-9_-]+)'\s*\)", html))
referenced |= set(re.findall(r"\btext\(\s*'([A-Za-z0-9_-]+)'", html))
referenced |= set(re.findall(r"\bprogress\(\s*'([A-Za-z0-9_-]+)'", html))
missing = sorted(referenced - defined)
check(not missing, f"JS 引用的 DOM id 均已定义（缺失：{missing or '无'}）")

main_path = ROOT / "backend" / "main.py"
main_src = main_path.read_text(encoding="utf-8") if main_path.exists() else ""
check(bool(main_src), "backend/main.py 存在且非空")
check("APP_VERSION" in main_src, "main.py 定义了 APP_VERSION")
check(
    "read_temperature" in main_src and "read_memory_bandwidth" in main_src,
    "main.py 保留了温度与 DDR 读数函数",
)

print()
if failures:
    print(f"失败 {len(failures)} 项")
    sys.exit(1)
print("全部通过")
