FROM cgr.dev/chainguard/wolfi-base:latest

ARG VERSION=dev

LABEL org.opencontainers.image.title="autowiki" \
      org.opencontainers.image.description="Git-backed documentation portal" \
      org.opencontainers.image.source="https://github.com/ardikabs/autowiki" \
      org.opencontainers.image.version="${VERSION}"

RUN apk add --no-cache \
      python-3.12 \
      py3.12-pip \
      nginx \
      git \
      tini \
      ca-certificates \
    && (getent group nginx || addgroup -S nginx) \
    && (getent passwd nginx || adduser -S -D -h /var/cache/nginx -s /sbin/nologin -G nginx nginx) \
    && python3.12 -m venv /opt/venv

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    AUTOWIKI_VERSION="${VERSION}"

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY lib/runner.py /app/runner.py
COPY site/index.html /site/index.html
COPY site/autowiki-nav.js /site/autowiki-nav.js
COPY site/404.html /site/404.html
COPY site/favicon.svg /site/favicon.svg
COPY conf/nginx.conf /etc/nginx/nginx.conf

RUN mkdir -p /srv/docs /repos /run /tmp/nginx/client_temp /var/lib/nginx/tmp /var/log/nginx \
    && chown -R nginx:nginx /var/lib/nginx /var/log/nginx /tmp/nginx

ARG COMMIT=unknown
ARG BUILD_TIME=unknown

LABEL org.opencontainers.image.revision="${COMMIT}" \
      org.opencontainers.image.created="${BUILD_TIME}"

ENV AUTOWIKI_COMMIT="${COMMIT}" \
    AUTOWIKI_BUILD_TIME="${BUILD_TIME}"

EXPOSE 8080

# tini reaps processes orphaned by build tools; Python as PID 1 would not.
ENTRYPOINT ["/sbin/tini", "--"]
CMD ["/opt/venv/bin/python", "/app/runner.py"]
