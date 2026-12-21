FROM local/menderbug-test-base:1
RUN --mount=type=bind,target=/tools cd /tools && \
    echo '062d34222ad13e0cc312a4c02d73f059e86a4acbfbdea8f8f76b28c99f306922  setuptools-80.9.0-py3-none-any.whl' | sha256sum -c - && \
    echo '708e7481cc80179af0e556bbf0cc00b8444c7321e2700b8d8580231d13017248  wheel-0.45.1-py3-none-any.whl' | sha256sum -c - && \
    uv pip install --system --offline --no-deps --no-index setuptools-80.9.0-py3-none-any.whl wheel-0.45.1-py3-none-any.whl
