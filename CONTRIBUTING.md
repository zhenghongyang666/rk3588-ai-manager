# 贡献指南

感谢你愿意改进这个项目。下面几件事能让 PR 顺利合并。

## 提 Issue

- **Bug**：附上板子型号、内核版本（`uname -a`）、面板版本（页面标题或 `/api/health`）、
  复现步骤，以及相关接口的返回（`curl -s http://127.0.0.1:9090/api/...`）
- **功能建议**：先说你遇到的实际场景，再描述期望行为。只说"加个 X"很难判断值不值得做
- **指标读不到**：贴 `cat /sys/class/devfreq/*/load`、`ls /sys/class/thermal/` 的实际输出，
  不同 BSP 的路径和文件格式差异很大

提交前请移除日志里的 API Key、密码等敏感信息。

## 提 PR

1. 围绕**一个明确的问题**改，不要顺手重构无关代码
2. 改动涉及解析逻辑时，同步更新 `tests/smoke_test.py` 的夹具与断言
3. 提交前自测：

   ```bash
   python -m compileall -q backend tests
   python tests/smoke_test.py
   docker compose up -d --build
   ```

4. PR 描述里写清楚：改了什么、为什么这么改、怎么验证的

## 代码约定

- **注释解释"为什么"，不解释"是什么"**。比如"为什么必须挂整个 `/sys`"要比"读取温度文件"有用得多
- 读 sysfs 的地方一律容错：文件不存在、权限不足、格式变化都不能让接口 500，降级为 `null`/`0`
- 指标口径要与内核文档或 `watch` 命令一致，避免自己造一套语义
- 后端保持 `--workers 1`：CPU 差分和操作锁都在进程内

## 分支与提交

- 从 `main` 开分支，命名随意但尽量说明意图（`fix/thermal-symlink`）
- 提交信息用祈使句，首行不超过 72 字符
- 涉及行为变更的，同步更新 `CHANGELOG.md` 与文档

## 许可

提交的代码默认以 [MIT](LICENSE) 许可发布。
