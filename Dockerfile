# WakeBack server (server/app.py + the viewer) as a container, for the NAS.
# Built by GitHub on every change: ghcr.io/jb65uk/wakeback-server:latest (amd64 + arm64).
FROM python:3.12-slim
WORKDIR /app
# The server runs as this ordinary user (10001), not root. server/docker-entrypoint.sh starts as root only
# long enough to hand it the data folder (root's, from older versions), then drops to it with setpriv
# (part of the base image; the check here fails the build, not the NAS, if that ever changes).
RUN groupadd --system --gid 10001 wakeback \
 && useradd --system --uid 10001 --gid 10001 --create-home --home-dir /home/wakeback --shell /usr/sbin/nologin wakeback \
 && mkdir -p /app/data && chown 10001:10001 /app/data \
 && setpriv --reuid=10001 --regid=10001 --clear-groups --no-new-privs true
COPY server/requirements.txt server/requirements.txt
RUN pip install --no-cache-dir -r server/requirements.txt
COPY server/ server/
COPY viewer/ viewer/
# the code is root's and read-only to the server, so it is compiled now rather than at every start
RUN python -m compileall -q server
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# sessions, venues, accounts: keep this folder on the NAS so updates never touch your data
VOLUME /app/data
EXPOSE 5000
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/hello', timeout=4)"
ENTRYPOINT ["sh", "/app/server/docker-entrypoint.sh"]
# one process (the server keeps files consistent with an in-process lock), several threads for many phones
CMD ["gunicorn", "--workers", "1", "--threads", "8", "--bind", "0.0.0.0:5000", "--timeout", "180", "--chdir", "server", "app:app"]
