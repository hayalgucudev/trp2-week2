# Halden harness (sandbox-ready). Stdlib-only runtime; tzdata for US/Eastern.
# Build: docker buildx build --platform linux/amd64 -t halden-final .
FROM python:3.12-slim
WORKDIR /app
# git is needed for product repos / commit evidence. tzdata for US/Eastern.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir tzdata
COPY harness ./harness
COPY checks ./checks
COPY tools ./tools
COPY pricing.json ./pricing.json
ENV PYTHONUNBUFFERED=1 PORT=8080
# Defaults; sandbox supplies SIMHOURS_* env vars. Missing vars must not crash startup.
ENV REPO_URL=https://github.com/hayalgucudev/trp2-week2
EXPOSE 8080
# All working files go under SIMHOURS_WORKDIR when set; /app/data is the default.
VOLUME ["/app/data"]
CMD ["python", "-m", "harness"]
