FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# 固定版本：板上重建时不会因为上游小版本变化而行为漂移
# pyyaml 用于在网页保存 compose 前做语法校验
RUN pip install --no-cache-dir \
        "fastapi==0.115.6" \
        "uvicorn[standard]==0.34.0" \
        "docker==7.1.0" \
        "PyYAML==6.0.2"

COPY backend /app/backend

EXPOSE 9090

# --workers 1 是硬要求，不是默认值：
#   CPU 使用率靠进程内的上一次采样做差分，多 worker 会各算各的（读数抖动）；
#   切模型的互斥锁、配置应用的运行状态也都在进程内，多 worker 等于没锁。
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "9090", "--workers", "1"]
