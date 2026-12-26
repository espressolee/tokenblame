# TokenBlame for Windows: see docs/advanced.md, "Windows (Docker)". Python, Git and zstd (Codex compresses its older logs), no network at run time.
FROM python:3.12-slim
LABEL org.opencontainers.image.version="3.1.2"
# The mounted repositories belong to another user, so Git needs `safe.directory` to read them.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git zstd \
 && rm -rf /var/lib/apt/lists/* \
 && git config --system --add safe.directory '*' \
 && useradd --create-home --uid 1000 tokenblame \
 && install -d -o tokenblame -g tokenblame -m 700 /data \
 && install -d -o tokenblame -g tokenblame /out
COPY tokenblame /app/tokenblame
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1 TOKENBLAME_DIR=/data TOKENBLAME_SCAN_ROOTS=/repos
USER tokenblame
WORKDIR /home/tokenblame
# The SQLite files stay on /data (a Docker volume): file locks and modes are not dependable on a Windows folder.
# Only the finished page is copied to /out.
ENTRYPOINT ["sh", "-c", "python -m tokenblame.cli \"$@\"; code=$?; for f in /data/*observatory.html; do [ ! -f \"$f\" ] || cp \"$f\" /out/ || code=1; done; exit $code", "tokenblame"]
