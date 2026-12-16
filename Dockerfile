# Halden harness: the code uses only the standard library (tzdata is just time-zone data).
FROM python:3.12-slim
WORKDIR /app
# Only for US Eastern time-zone data. The code falls back to fixed Eastern standard time if this is missing.
RUN pip install --no-cache-dir tzdata
COPY harness ./harness
COPY tools ./tools
ENV PYTHONUNBUFFERED=1 PORT=8080 DATA_DIR=/app/data
# Put your own GitHub address here so describe() and release records point at your repo.
ENV REPO_URL=https://github.com/hayalgucudev/trp2-week2
EXPOSE 8080
VOLUME ["/app/data"]
CMD ["python", "-m", "harness"]
