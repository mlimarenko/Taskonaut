# Supplied by the workspace toolchain matrix. Server qualification uses Python 3.15.3.
ARG TASKONAUT_PYTHON_BASE_IMAGE
ARG TASKONAUT_UV_IMAGE
ARG TASKONAUT_RUST_IMAGE
FROM ${TASKONAUT_UV_IMAGE} AS uv-source
FROM ${TASKONAUT_RUST_IMAGE} AS rust-source
FROM node:26.15.1-bookworm-slim AS ui
RUN test "$(node --version)" = "v26.15.1" \
    && npm install --global --no-fund --no-audit npm@12.2.3 \
    && test "$(npm --version)" = "12.2.3"
WORKDIR /build/server
COPY server/package.json server/package-lock.json ./
RUN npm ci
COPY server/tsconfig.json ./
COPY server/frontend ./frontend
COPY server/native/web ./native/web
COPY server/scripts ./scripts
# Only the compiled UI depends on the release version, not npm ci.
ARG VERSION=""
ENV VITE_APP_VERSION=${VERSION}
RUN npm run build

FROM ${TASKONAUT_PYTHON_BASE_IMAGE} AS python-base
ARG TASKONAUT_PYTHON_BASE_IMAGE
RUN printf '%s\n' "$TASKONAUT_PYTHON_BASE_IMAGE" | grep -Eq ':3\.15\.3-slim-trixie$'
RUN test "$(/usr/local/bin/python3 -I -c 'import platform; print(platform.python_version())')" = "3.15.3"
RUN sed -i 's|^URIs: http://deb.debian.org/|URIs: https://deb.debian.org/|' /etc/apt/sources.list.d/debian.sources \
    && apt-get update --error-on=any && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app

FROM python-base AS native-build
ARG TASKONAUT_UV_IMAGE
ARG TASKONAUT_RUST_IMAGE
COPY --from=rust-source /usr/local/cargo /usr/local/cargo
COPY --from=rust-source /usr/local/rustup /usr/local/rustup
ENV CARGO_HOME=/usr/local/cargo RUSTUP_HOME=/usr/local/rustup RUSTUP_AUTO_INSTALL=0 PATH="/usr/local/cargo/bin:${PATH}"
RUN test "$(printf '%s\n' "$TASKONAUT_UV_IMAGE" | grep -Ec ':0\.14\.0$')" -eq 1 \
    && test "$(printf '%s\n' "$TASKONAUT_RUST_IMAGE" | grep -Ec ':6\.0\.15_rust-1\.101$')" -eq 1 \
    && test "$(rustc --version | awk '{print $2}')" = "1.101.0"
RUN apt-get update && apt-get install -y --no-install-recommends build-essential && rm -rf /var/lib/apt/lists/*

FROM native-build AS dependencies
COPY pyproject.toml uv.lock ./
COPY server/native/pyproject.toml ./server/native/
# Propagate the approved owner's installed default into vendored build backends;
# a dependency's floating rust-toolchain.toml must not initiate a channel install.
# The product uses OpenAI/LiteLLM only; omit the optional Anthropic SDK from the
# runtime image (it is not imported and its docstring triggers Trivy secret scans).
RUN --mount=type=bind,from=uv-source,source=/uv,target=/usr/local/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    test "$(uv --version | awk '{print $2}')" = "0.14.0" && \
    toolchain="$(rustup default)" && \
    rustup run "${toolchain%% *}" uv sync --frozen --no-dev --no-install-workspace --package taskonaut-pydantic --no-install-package anthropic

FROM python-base AS server
# Patch the shipped decoder without invalidating the native dependency build.
RUN apt-get update && apt-get install -y --no-install-recommends libbrotli1=1.1.0-2+deb13u1 \
    && rm -rf /var/lib/apt/lists/*
# Permissions are normalized where each tree enters the image with the same
# a+rX rule the removed recursive pass applied. A restrictive checkout or
# builder umask must not leave the tree unreadable for UID 10001, and plain
# files must not gain execute bits.
COPY --chmod=0644 pyproject.toml uv.lock LICENSE NOTICE ./
COPY --chmod=a+rX server/native/pyproject.toml ./server/native/
COPY --chmod=a+rX --from=dependencies /app/.venv /app/.venv
COPY --chmod=a+rX server/app ./server/app
COPY --chmod=a+rX server/native/src ./server/native/src
COPY --chmod=a+rX --from=ui /build/server/native/src/taskonaut/static ./server/native/src/taskonaut/static
COPY --chmod=a+rX server/native/skills ./server/native/skills
COPY --chmod=0644 server/native/instructions.md server/native/desktop.py server/native/browser_guest.py server/native/browser_driver.py server/native/ocu_guest.py server/native/code_intelligence.py server/native/hatch_build.py ./server/native/
COPY --chmod=0644 server/LICENSE server/UPSTREAM.toml ./server/
COPY --chmod=a+rX server/frontend/components/ui/LICENSE ./server/frontend/components/ui/LICENSE
# Package installation needs uv, but the serving runtime needs neither the
# build tool nor its dependency cache. Mounts keep both out of image layers.
# The serving process also has no use for the base interpreter's pip bootstrap.
RUN --mount=type=bind,from=uv-source,source=/uv,target=/usr/local/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    test "$(uv --version | awk '{print $2}')" = "0.14.0" && \
    umask 022 && uv sync --frozen --no-dev --no-editable --package taskonaut-pydantic --no-install-package anthropic \
    && /usr/local/bin/python3 -I -m pip --isolated --disable-pip-version-check uninstall --yes pip \
    && /usr/local/bin/python3 -I -c "import shutil, sysconfig; from pathlib import Path; paths = (Path(sysconfig.get_path('stdlib')) / 'ensurepip', Path(sysconfig.get_path('purelib')) / 'pip'); [shutil.rmtree(path) for path in paths if path.exists()]"
COPY --chmod=0644 server/render_start.py server/docker_start.py server/docker_healthcheck.py ./
COPY --chmod=0644 images/server/verify_runtime.py ./verify_runtime.py
RUN umask 022 && /app/.venv/bin/python -c "from taskonaut.product_deployment import check_runtime_dependencies; check_runtime_dependencies()"
RUN useradd --uid 10001 --create-home workspace && mkdir -m 0700 /data && chown workspace:workspace /data
ARG VERSION=""
ARG TASKONAUT_BUILD_SHA
ARG TASKONAUT_SOURCE_URL
# The revision stamp is the only layer that changes with every commit. Write it
# explicitly readable instead of normalizing the whole tree afterwards, so a
# restrictive umask cannot hide it from UID 10001 and a new revision does not
# re-traverse /app.
RUN test -n "$TASKONAUT_BUILD_SHA" && test -n "$TASKONAUT_SOURCE_URL" \
    && printf '%s\n' "$TASKONAUT_BUILD_SHA" > /app/build-revision \
    && chmod 0644 /app/build-revision
LABEL org.opencontainers.image.title="Taskonaut server" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.source="${TASKONAUT_SOURCE_URL}" \
      org.opencontainers.image.revision="${TASKONAUT_BUILD_SHA}"
ENV DATA_DIR=/data PYTHONUNBUFFERED=1 TASKONAUT_CORE=pydantic TASKONAUT_VERSION=${VERSION} PATH="/app/.venv/bin:${PATH}"
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s CMD /app/.venv/bin/python /app/docker_healthcheck.py
# Root adopts dedicated /data at bootstrap. docker_start.py clears supplementary
# groups and drops to GID/UID 10001 before any command exec.
# trivy:ignore:DS-0002
USER 0
ENTRYPOINT ["/app/.venv/bin/python", "/app/docker_start.py"]
