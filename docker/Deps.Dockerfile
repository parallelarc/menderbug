FROM local/menderbug-test-build:1 AS deps
COPY wheels/ /wheels/
RUN uv pip install --prefix /packages --no-deps --no-index --offline /wheels/*.whl
COPY private/ /packages/lib/python3.12/site-packages/
RUN chmod -R u=rwX,go=rX /packages

FROM local/menderbug-test-build:1
COPY --from=deps /packages/ /usr/local/
