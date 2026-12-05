FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py serve.py memory.py mock_catalog.json ./

EXPOSE 8000

# serve.py runs uvicorn; set TLS_SELF_SIGNED=true (and e.g. PORT=443) to serve wss:// directly.
CMD ["python", "serve.py"]
