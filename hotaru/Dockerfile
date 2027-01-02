FROM ghcr.io/home-assistant/base:latest

ARG BUILD_ARCH
ARG BUILD_VERSION

RUN apk add --no-cache python3 py3-yaml curl gzip

# PEP 668 (externally-managed-environment) в этом образе включён: пишем в
# /usr/local/lib/python3.14/site-packages через --break-system-packages.
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m pip install --no-cache-dir --break-system-packages -r /tmp/requirements.txt

COPY subctl.py hotaru.py weblogin.py /app/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

LABEL io.hass.version="${BUILD_VERSION}" \
      io.hass.type="app" \
      io.hass.arch="${BUILD_ARCH}"

CMD ["/run.sh"]