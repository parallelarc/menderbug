ARG BASE=local/mr-test-build:1
FROM ${BASE} AS deps
COPY wheels/ /wheels/
RUN uv pip install --prefix /packages --no-deps --no-index --offline /wheels/*.whl
COPY private/ /packages/lib/python3.12/site-packages/
RUN chmod -R u=rwX,go=rX /packages

FROM ${BASE}
COPY --from=deps /packages/ /usr/local/
