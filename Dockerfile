FROM python:3.12-slim
WORKDIR /srv/app
COPY The_Last_Chance_build_0_3_5.zip /tmp/the-last-chance.zip
RUN echo "98cf86309df2e631697d27becebc6bab5f1f11609d154dba4ab0eac5586ce166  /tmp/the-last-chance.zip" | sha256sum -c - \
    && apt-get update \
    && apt-get install -y --no-install-recommends unzip \
    && unzip -q /tmp/the-last-chance.zip -d /tmp/the-last-chance \
    && cp -a /tmp/the-last-chance/The_Last_Chance_029/. /srv/app/ \
    && rm -rf /tmp/the-last-chance /tmp/the-last-chance.zip /var/lib/apt/lists/*
RUN pip install --no-cache-dir .
ENV PYTHONUNBUFFERED=1
EXPOSE 10000
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-10000}"]
