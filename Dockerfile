FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Rome \
    ARIOBOT_DATABASE=/data/ariobot.sqlite3

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata libc6-i386 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 ariobot \
    && useradd --system --uid 10001 --gid ariobot --create-home ariobot \
    && mkdir -p /data \
    && chown ariobot:ariobot /data

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY ariobot/ ./ariobot/
COPY polygen/ ./polygen/

USER ariobot

CMD ["python", "-m", "ariobot"]