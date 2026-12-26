# One image for all the programs. What comes after its name says which: poll, work or check.
#
#   make image                   tries it as well
#   make image TARGET=compare    the measuring job for compare/

ARG BASE=python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

FROM ${BASE} AS build
RUN python -m venv /app
COPY release/requirements.txt .
# Only files whose fingerprint is in the list, and nothing that would have to be compiled here.
RUN /app/bin/pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.txt \
    && /app/bin/pip uninstall --yes --quiet pip
COPY src/feedlag /app/lib/python3.13/site-packages/feedlag
RUN python -m compileall -q /app/lib/python3.13/site-packages/feedlag

FROM ${BASE} AS programs
COPY --from=build /app /app
ENV PATH=/app/bin:$PATH PYTHONUNBUFFERED=1
USER 10001
ENTRYPOINT ["python", "-m", "feedlag.cli"]

# The same programs, and with them the replay and some recorded traffic.
FROM programs AS compare
WORKDIR /compare
COPY tools tools
COPY release release
COPY compare compare
ENTRYPOINT ["python", "-m", "compare.job"]
