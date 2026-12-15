FROM local/mr-test-build:1
RUN --mount=type=bind,source=wheels,target=/wheels uv pip install --system --no-deps --no-index --offline /wheels/*.whl
COPY --chmod=u=rwX,go=rX private/ /usr/local/lib/python3.12/site-packages/
