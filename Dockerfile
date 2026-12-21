FROM ghcr.io/pushikoo/plugin-base:py3.12
COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
ARG PLUGIN_VERSION=0.0.0+local
RUN SETUPTOOLS_SCM_PRETEND_VERSION="$PLUGIN_VERSION" pip install --no-cache-dir . && pip check
CMD ["uvicorn", "pushikoo_pusher_dingtalk.main:app", "--host", "0.0.0.0", "--port", "8000"]
