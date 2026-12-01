FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1
RUN pip install --no-cache-dir cryptography
COPY bridge.py dvrip.py LICENSES.txt /app/
ENTRYPOINT ["python", "/app/bridge.py", "/config/cameras.toml", "--bind", "0.0.0.0", "--port", "8080"]
