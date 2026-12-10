# 纯 Python 标准库实现，无需任何第三方依赖，使用精简基础镜像。
FROM python:3.11-slim

WORKDIR /app

# 只拷贝应用包；样例与测试不进入运行镜像。
COPY app/ /app/app/

ENV PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    DATA_DIR=/data

RUN mkdir -p /data && adduser --system --no-create-home appuser \
    && chown -R appuser /data /app
USER appuser

VOLUME ["/data"]
EXPOSE 8080

# 内置流式 WSGI 服务（wsgiref 线程服务器），所有上传/构建均落盘流式处理。
# 不使用 -I：隔离模式会把工作目录移出 sys.path，导致 -m 找不到 app 包；
# 容器内无用户 site-packages，WORKDIR /app 即唯一本地包路径。
CMD ["python", "-m", "app.webapp"]
