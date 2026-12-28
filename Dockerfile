FROM songloft/songloft:2.13.17

USER root

# Install python3 (stdlib only for bridge/bootstrap), curl, and pip for huggingface_hub in a venv
RUN apk add --no-cache python3 py3-pip curl ca-certificates \
    && python3 -m venv /opt/pyvenv \
    && /opt/pyvenv/bin/pip install --no-cache-dir -i https://pypi.org/simple huggingface_hub

# Download go-music-dl backend binary (v1.1.13 linux amd64, static Go binary)
RUN mkdir -p /opt/music-dl \
    && curl -fsSL -o /tmp/gmdl.tar.gz https://github.com/guohuiyuan/go-music-dl/releases/download/v1.1.13/go-music-dl_linux_amd64.tar.gz \
    && tar -xzf /tmp/gmdl.tar.gz -C /opt/music-dl music-dl \
    && rm -f /tmp/gmdl.tar.gz \
    && chmod +x /opt/music-dl/music-dl

COPY miot.jsplugin.zip go-music-dl.jsplugin.zip /opt/plugins/

COPY cdn_bridge.py bootstrap.py backup.py fetch_relay.py /opt/songloft-hf/
COPY entrypoint.sh /opt/songloft-hf/entrypoint.sh
RUN chmod +x /opt/songloft-hf/entrypoint.sh /opt/music-dl/music-dl

# Prepare writable data dirs for any runtime UID
RUN mkdir -p /app/data /app/music /app/data/gmdl \
    && chmod -R 777 /app/data /app/music /opt/songloft-hf /opt/plugins

ENV LISTEN_PORT=58091
ENV MUSIC_DIR=/app/music
ENV TZ=Asia/Shanghai

WORKDIR /app

EXPOSE 58091

ENTRYPOINT ["/opt/songloft-hf/entrypoint.sh"]
