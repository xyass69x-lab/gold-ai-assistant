FROM python:3.12-slim

WORKDIR /srv/app

# Fetch the exact, versioned 0.3.5 source archive from the public project repository.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL "https://raw.githubusercontent.com/xyass69x-lab/the-last-chance/18ef24d5df5664a02ff3f3302caf0b6e6d3d0ef4/The_Last_Chance_build_0_3_5.zip" -o /tmp/the-last-chance.zip \
    && echo "98cf86309df2e631697d27becebc6bab5f1f11609d154dba4ab0eac5586ce166  /tmp/the-last-chance.zip" | sha256sum -c - \
    && unzip -q /tmp/the-last-chance.zip -d /tmp/the-last-chance \
    && cp -a /tmp/the-last-chance/The_Last_Chance_029/. /srv/app/ \
    && rm -rf /tmp/the-last-chance /tmp/the-last-chance.zip

RUN pip install --no-cache-dir .

ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
