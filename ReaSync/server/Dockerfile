# ReaSync server in a container. Build and run with the compose file next to this:
#   cd ReaSync/server && docker compose up -d --build
# (The build context is the ReaSync folder: the server needs the client files too, it hands them out.)
FROM python:3.12-slim

# openssl makes the encryption certificate; ffmpeg makes the small proxies of big audio files
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssl ffmpeg \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --system --uid 10001 --user-group --home-dir /data --shell /usr/sbin/nologin reasync \
 && mkdir -p /data /opt/reasync && chown reasync:reasync /data && chmod 0750 /data

# the server, plus the client files it offers as updates (the same set install_server.sh copies)
COPY *.py *.lua *.md *.png *.ico *.bat /opt/reasync/
COPY server/reasync-docker.sh /usr/local/bin/reasync
RUN sed -i 's/\r$//' /usr/local/bin/reasync && chmod 0755 /usr/local/bin/reasync \
 && rm -f /opt/reasync/reasync_migrate.py && python3 -m compileall -q /opt/reasync

ENV PYTHONUNBUFFERED=1 PORT=9340 WEB_PORT=8080 ADVERTISE=""
USER reasync
VOLUME /data
EXPOSE 9340/tcp 8080/tcp
ENTRYPOINT ["/usr/local/bin/reasync"]
CMD ["run"]
