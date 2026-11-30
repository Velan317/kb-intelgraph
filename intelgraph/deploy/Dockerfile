# intelgraph central server. Build from the repo root:  docker build -f deploy/Dockerfile -t intelgraph .
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 intelgraph
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[all]"
USER intelgraph
# /data holds graph.db, its state file, users.json and repo clones; mount a volume there.
VOLUME ["/data"]
ENV INTELGRAPH_CONFIG=/data/intelgraph.toml
EXPOSE 8740
HEALTHCHECK CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8740/healthz')"
CMD ["intelgraph", "central"]
