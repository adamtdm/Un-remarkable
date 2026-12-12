FROM python:3.12-slim

# Prevent Python from writing .pyc files and buffer stdout/stderr
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RMC_DATA_DIR=/data \
    RMC_HOST=0.0.0.0 \
    RMC_PORT=8099

WORKDIR /app

# Install system dependencies. LibreOffice (headless) converts Word/PowerPoint/Excel/OpenDocument
# to PDF; Carlito/Caladea/Liberation are metric-compatible stand-ins for Calibri/Cambria/Arial/Times.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libwebp7 \
    curl \
    ca-certificates \
    libreoffice-writer-nogui \
    libreoffice-impress-nogui \
    libreoffice-calc-nogui \
    fonts-liberation \
    fonts-crosextra-carlito \
    fonts-crosextra-caladea \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Install Python packages
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir .

# Create non-root user and data volume
RUN useradd -u 1000 -m -s /bin/bash rmc && \
    mkdir -p /data && \
    chown -R rmc:rmc /app /data

USER rmc
VOLUME ["/data"]

EXPOSE 8099

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD curl -f http://localhost:8099/api/status || exit 1

ENTRYPOINT ["rmcompanion"]
CMD ["run"]
