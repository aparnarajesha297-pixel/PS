FROM python:3.12-slim
RUN pip install --no-cache-dir requests==2.32.3 numpy==2.1.3 kubernetes==31.0.0
COPY promclient.py autoscaler.py analytics.py /app/
WORKDIR /app
