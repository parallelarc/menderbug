# syntax=docker/dockerfile:1
ARG CLI=local/menderbug:latest
ARG BASE=local/menderbug-test-base:1
FROM ${CLI} AS cli
FROM ${BASE}
COPY --from=cli /usr/local/lib/codex /usr/local/lib/codex
ENV PATH="/usr/local/lib/codex/bin:/usr/local/lib/codex/codex-path:${PATH}"
