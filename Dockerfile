FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-lato \
    fonts-noto-core \
    fonts-noto-extra \
    fontconfig \
    && fc-cache -f -v \
    && rm -rf /var/lib/apt/lists/*

# Install uv.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
 
WORKDIR /app
 
# Copy project files
COPY pyproject.toml* uv.lock* ./
 
# Install dependencies using uv
RUN uv sync --frozen --no-dev --no-cache
COPY ./data /app/data
COPY ./src /app/src
COPY ./templates /app/templates
COPY ./pipelines /app/pipelines

# Starts the API and the Kafka pipeline worker(s); see start_combined.sh and pipelines/README.md
COPY start_combined.sh /app/start_combined.sh
RUN chmod +x /app/start_combined.sh


RUN uv pip install playwright && \
    uv run playwright install --with-deps chromium
 
# Expose the Fastapi port (default: 8000)
EXPOSE 8000
 
# Run the API and the Kafka pipelines (set RUN_PIPELINES=false for the API only).
ENTRYPOINT ["/bin/bash", "/app/start_combined.sh"]
