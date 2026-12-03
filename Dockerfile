# 分拣线推理网关镜像（FastAPI + 两个本地模型样例）
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 再拷业务代码与实测脚本（verify profile 会用到 scripts/）
COPY app ./app
COPY scripts ./scripts

EXPOSE 8000

# 容器内健康检查（slim 镜像没有 curl，用标准库 urllib）
HEALTHCHECK --interval=5s --timeout=3s --start-period=6s --retries=10 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"

# 默认启动推理网关；可被 compose 的 verify 服务覆盖为实测脚本
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
