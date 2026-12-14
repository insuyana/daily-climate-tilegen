# tilecube image: runs the daily job (`python -m tilecube.runner --job JOB`).
#
#   docker build -f deploy/Dockerfile -t tilecube:dev --build-arg VERSION=dev .
#
# Python 3.12 + zarr 3 ON PURPOSE: the EDH stores are Zarr v3 and zarr 2 reads them as nonexistent without an error.
# The cubes themselves are still written in Zarr v2 format (see _v2_kwargs in tilecube/zarrstore.py).
FROM python:3.12-slim

ARG VERSION=dev
LABEL org.opencontainers.image.title="tilecube" \
      org.opencontainers.image.version="${VERSION}"

RUN useradd --create-home --uid 1000 tilecube

WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY pyproject.toml /app/pyproject.toml
COPY tilecube /app/tilecube
COPY conf /app/conf
RUN pip install --no-cache-dir --no-deps -e /app \
 && mkdir -p /work \
 && chown -R tilecube /work

# /work is ephemeral: downloaded files are deleted at the end unless keep_local is set (conf/storage.yml).
ENV TILEGEN_WORKDIR=/work \
    TILECUBE_CONF=/app/conf \
    PYTHONUNBUFFERED=1

USER tilecube
CMD ["tilecube", "--help"]
