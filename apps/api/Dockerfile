FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# psycopg 3 通过 PyPI 二进制轮（psycopg[binary]）安装，自带所需运行库，无需系统包或编译工具链。
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY alembic.ini ./alembic.ini
COPY app ./app
COPY migrations ./migrations

RUN mkdir -p /data/private

EXPOSE 8000

# 单服务入口：uvicorn 提供 API，同时以独立子进程运行 python -m app.worker
CMD ["python", "-m", "app.serve"]
