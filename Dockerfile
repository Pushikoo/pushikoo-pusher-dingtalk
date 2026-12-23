FROM ghcr.io/pushikoo/plugin-base:py3.12
COPY pyproject.toml uv.lock README.md LICENSE ./
# Install the exact dependency set from uv.lock; the project itself is installed without resolving.
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.8,source=/uv,target=/usr/local/bin/uv \
    uv export --frozen --no-dev --no-emit-project --format requirements-txt -o /tmp/requirements.txt && \
    pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY src/ src/
ARG PLUGIN_VERSION=0.0.0+local
RUN SETUPTOOLS_SCM_PRETEND_VERSION="$PLUGIN_VERSION" pip install --no-cache-dir --no-deps . && pip check
CMD ["uvicorn", "pushikoo_pusher_dingtalk.main:app", "--host", "0.0.0.0", "--port", "8000"]
