FROM python:3.12-slim
WORKDIR /srv/app
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm \
    && npm install --global dukascopy-node@1.52.0 \
    && apt-get clean && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
ENV PYTHONUNBUFFERED=1
EXPOSE 10000
CMD ["sh", "-c", "uvicorn app.adamas_math_flow:app --host 0.0.0.0 --port ${PORT:-10000}"]
