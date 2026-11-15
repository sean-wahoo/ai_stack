# syntax=docker/dockerfile:1
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /tmp/requirements.txt
COPY mcp_server.py /app/mcp_server.py
EXPOSE 8002
CMD ["python", "mcp_server.py", "--host", "0.0.0.0", "--port", "8002"]
