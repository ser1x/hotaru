FROM ghcr.io/home-assistant/base:latest

ARG BUILD_ARCH
ARG BUILD_VERSION

# В образе есть python3 и curl, но нет pip; python помечен PEP 668
# (externally-managed). Поэтому зависимости ставим в отдельную виртуальную
# среду /opt/venv и запускаем приложение её интерпретатором (см. run.sh).
RUN apk add --no-cache python3 python3-dev libffi-dev openssl-dev \
 && python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --upgrade pip

COPY requirements.txt /tmp/requirements.txt
RUN /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt

COPY subctl.py hotaru.py weblogin.py /app/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

LABEL io.hass.version="${BUILD_VERSION}" \
      io.hass.type="app" \
      io.hass.arch="${BUILD_ARCH}"

ENV PATH="/opt/venv/bin:${PATH}"

ENTRYPOINT ["/run.sh"]