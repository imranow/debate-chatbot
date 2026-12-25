FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Runtime dependencies only (requirements-dev.txt is deliberately not copied).
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY backend /app/backend
COPY scripts /app/scripts

# Build the keyword (BM25) index from the transcript CSV. The CSV is not in git,
# so it has to be in the repository root of whoever runs the build; without it
# the build fails here. Building in the image, rather than shipping a pickle
# made elsewhere, guarantees the same Python and library versions write and read
# it. Only the finished index is copied into the final image.
FROM base AS bm25-index
COPY debate_transcripts_v3_2020-02-26.csv /app/
RUN python scripts/build_bm25.py --output /app/data/bm25_index.pkl

FROM base
COPY --from=bm25-index /app/data/bm25_index.pkl /app/data/bm25_index.pkl
COPY README.md /app/README.md

# Refuse to start without the index instead of quietly serving Pinecone-only
# results, which is how keyword search stayed off unnoticed.
ENV REQUIRE_BM25=true

# Cloud Run injects PORT and expects the container to listen on it. The default
# is 8080 and is kept here so the image also runs unchanged under `docker run`
# and under ECS, which sets PORT explicitly.
ENV PORT=8080
EXPOSE 8080

# `exec` replaces the shell so uvicorn becomes PID 1 and receives SIGTERM
# directly. Without it the shell holds PID 1, swallows the signal, and every
# scale-to-zero shutdown waits for Cloud Run's kill timeout instead of exiting
# promptly.
CMD ["sh", "-c", "exec uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
