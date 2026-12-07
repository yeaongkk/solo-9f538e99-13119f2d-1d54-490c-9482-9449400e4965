FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DRILL_DATA_DIR=/app/data

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用与数据生成脚本，并在构建镜像时生成一份确定性数据（镜像可独立运行）
COPY app ./app
COPY scripts ./scripts
RUN python scripts/generate_data.py --out /app/data --rows 2000

EXPOSE 8000

# 容器内也可用 `python scripts/drill_matrix.py http://drill-api:8000` 跑演练脚本
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
