FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    sqlite3 \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
    torch torchvision \
    && pip install --no-cache-dir \
    pytest ruff pyyaml numpy 'httpx>=0.27,<1'

RUN printf '%s\n' '#!/bin/sh' 'exec python3 /avgrs_workspace/tools/cli.py "$@"' > /usr/local/bin/avgrs \
    && chmod +x /usr/local/bin/avgrs

RUN useradd -m -u 1000 -s /bin/bash avgrs
WORKDIR /avgrs_workspace
USER avgrs
