.PHONY: help up down logs restart check test

help:  ## 显示可用命令
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

up:  ## 构建并启动
	docker compose up -d --build

down:  ## 停止并移除容器
	docker compose down

logs:  ## 跟踪日志
	docker compose logs -f --tail=100

restart:  ## 重启
	docker compose restart

check:  ## compose 与前端结构检查
	python tests/check_compose.py

test:  ## 语法检查 + 结构检查 + 解析冒烟测试
	python -m compileall -q backend tests
	python tests/check_compose.py
	python tests/smoke_test.py
