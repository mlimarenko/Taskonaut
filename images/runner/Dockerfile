# syntax=docker/dockerfile:1.7
ARG TASKONAUT_PYTHON_BASE_IMAGE
ARG TASKONAUT_UV_IMAGE
ARG TASKONAUT_GO_IMAGE
FROM scratch AS debian-archive
ADD https://deb.debian.org/debian/dists/trixie/InRelease /archive/deb.debian.org_debian_dists_trixie_InRelease
ADD https://deb.debian.org/debian/dists/trixie-updates/InRelease /archive/deb.debian.org_debian_dists_trixie-updates_InRelease
ADD https://deb.debian.org/debian-security/dists/trixie-security/InRelease /archive/deb.debian.org_debian-security_dists_trixie-security_InRelease
FROM ${TASKONAUT_UV_IMAGE} AS uv-source
# Rebuild the npm package's native payload from its published source with a
# supported Go; the npm tarball still ships binaries built with go1.22.12.
FROM ${TASKONAUT_GO_IMAGE} AS open-computer-use-build
ARG TASKONAUT_GO_IMAGE
ARG OPEN_COMPUTER_USE_COMMIT=375f19f37d1430764fe6bbea78c54c4fdfb4e3da
ARG OPEN_COMPUTER_USE_VERSION=1.1.7
RUN test "$(printf '%s\n' "$TASKONAUT_GO_IMAGE" | grep -Ec ':1\.27\.5-bookworm$')" -eq 1
WORKDIR /src
# A moved tag must fail here instead of shipping a different tree under 1.1.7.
RUN git init -q \
    && git remote add origin https://github.com/iFurySt/open-computer-use.git \
    && git fetch -q --depth 1 origin "refs/tags/v${OPEN_COMPUTER_USE_VERSION}" \
    && git checkout -q --detach FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "$OPEN_COMPUTER_USE_COMMIT" \
    && test "$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
        plugins/open-computer-use/.codex-plugin/plugin.json | head -n 1)" = "$OPEN_COMPUTER_USE_VERSION"
RUN set -eu; \
    for app in OpenComputerUseLinux OpenComputerUseWindows; do \
      (cd "apps/$app" \
        && GOTOOLCHAIN=local go mod download \
        && GOTOOLCHAIN=local go mod verify); \
    done; \
    git diff --exit-code; \
    test -z "$(git status --porcelain)"
RUN set -eu; \
    test "$(go version | awk '{print $3}')" = "go1.27.5"; \
    mkdir -p /out/linux/amd64 /out/linux/arm64 /out/windows/amd64 /out/windows/arm64; \
    for arch in amd64 arm64; do \
      (cd apps/OpenComputerUseLinux \
        && GOOS=linux GOARCH="$arch" CGO_ENABLED=0 GOPROXY=off GOTOOLCHAIN=local \
           go build -trimpath -ldflags "-s -w -X main.version=${OPEN_COMPUTER_USE_VERSION}" \
           -o "/out/linux/$arch/open-computer-use" .) || exit 1; \
      (cd apps/OpenComputerUseWindows \
        && GOOS=windows GOARCH="$arch" CGO_ENABLED=0 GOPROXY=off GOTOOLCHAIN=local \
           go build -trimpath -ldflags "-s -w -X main.version=${OPEN_COMPUTER_USE_VERSION}" \
           -o "/out/windows/$arch/open-computer-use.exe" .) || exit 1; \
    done
RUN set -eu; \
    for target in linux/amd64/open-computer-use linux/arm64/open-computer-use \
                  windows/amd64/open-computer-use.exe windows/arm64/open-computer-use.exe; do \
      test -s "/out/$target" || exit 1; \
      go version -m "/out/$target" | head -n 1 | grep -q 'go1\.27\.5' || exit 1; \
      go version -m "/out/$target" | grep -q "vcs.revision=${OPEN_COMPUTER_USE_COMMIT}" || exit 1; \
      go version -m "/out/$target" | grep -q 'vcs.modified=false' || exit 1; \
      go version -m "/out/$target" | grep -Eq 'build[[:space:]]+-trimpath' || exit 1; \
    done
RUN mkdir -p /legal/open-computer-use \
    && cp LICENSE /legal/open-computer-use/LICENSE \
    && printf '{"npm_package":"open-computer-use@%s","source":"https://github.com/iFurySt/open-computer-use/tree/%s","compiler":"%s","license":"MIT","kind":"derived-image security rebuild of the published npm native payload"}\n' \
        "$OPEN_COMPUTER_USE_VERSION" "$OPEN_COMPUTER_USE_COMMIT" "$(go version | awk '{print $3}')" \
        > /legal/open-computer-use/source.json
FROM ${TASKONAUT_PYTHON_BASE_IMAGE} AS runner
ARG TASKONAUT_PYTHON_BASE_IMAGE
ARG TASKONAUT_UV_IMAGE
ARG OPEN_COMPUTER_USE_VERSION=1.1.7
RUN test "$(printf '%s\n' "$TASKONAUT_PYTHON_BASE_IMAGE" | grep -Ec ':3\.15\.3-slim-trixie$')" -eq 1 \
    && test "$(printf '%s\n' "$TASKONAUT_UV_IMAGE" | grep -Ec ':0\.14\.0$')" -eq 1 \
    && test "$(python3 -I -c 'import platform; print(platform.python_version())')" = "3.15.3"

# Do not cache a lagging mirror's packages under a newer signed index.
RUN --mount=type=bind,from=debian-archive,source=/archive,target=/debian-archive \
    (cd /debian-archive && sha256sum *_InRelease > /tmp/apt-indexes.sha256) \
    && apt-get update --error-on=any \
    && (cd /var/lib/apt/lists && sha256sum --check /tmp/apt-indexes.sha256) \
    && rm /tmp/apt-indexes.sha256 \
    && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    ca-certificates curl xz-utils git ripgrep jq util-linux tar attr xvfb openbox xterm \
    xdotool chromium tint2 x11vnc x11-xserver-utils fonts-dejavu-core dbus-x11 \
    at-spi2-core python3-gi gir1.2-atspi-2.0 && rm -rf /var/lib/apt/lists/*
COPY server/native/src/taskonaut/coding_image.py /opt/taskonaut/coding_image.py
RUN python3 -c 'import runpy, subprocess; m = runpy.run_path("/opt/taskonaut/coding_image.py"); subprocess.run(["sh"], input=m["node_install_script"](), text=True, check=True)'
COPY server/native/src/taskonaut/tools/package.json server/native/src/taskonaut/tools/package-lock.json /opt/taskonaut/tools/
RUN npm ci --ignore-scripts --prefix /opt/taskonaut/tools && ln -s /opt/taskonaut/tools/node_modules/.bin/ocu /usr/local/bin/ocu
# Replace only the package's native payload; JS, API and the package license stay
# as published. Any version drift between the npm pin and the rebuild fails here.
RUN test "$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
      /opt/taskonaut/tools/node_modules/open-computer-use/package.json | head -n 1)" = "$OPEN_COMPUTER_USE_VERSION"
COPY --from=open-computer-use-build --chmod=0755 /out/linux/amd64/open-computer-use /opt/taskonaut/tools/node_modules/open-computer-use/dist/linux/amd64/open-computer-use
COPY --from=open-computer-use-build --chmod=0755 /out/linux/arm64/open-computer-use /opt/taskonaut/tools/node_modules/open-computer-use/dist/linux/arm64/open-computer-use
COPY --from=open-computer-use-build --chmod=0755 /out/windows/amd64/open-computer-use.exe /opt/taskonaut/tools/node_modules/open-computer-use/dist/windows/amd64/open-computer-use.exe
COPY --from=open-computer-use-build --chmod=0755 /out/windows/arm64/open-computer-use.exe /opt/taskonaut/tools/node_modules/open-computer-use/dist/windows/arm64/open-computer-use.exe
COPY --from=open-computer-use-build /legal/open-computer-use /opt/taskonaut/legal/open-computer-use
COPY --from=uv-source /uv /uvx /usr/local/bin/
ADD --chmod=0644 --checksum=sha256:1cc45f0d9906624c92d834f7890c75f1f6fc6e5216743a8a26cb089dd0ca72b3 https://raw.githubusercontent.com/astral-sh/uv/0.14.0/LICENSE-MIT /opt/taskonaut/legal/uv/LICENSE-MIT
ADD --chmod=0644 --checksum=sha256:c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4 https://raw.githubusercontent.com/astral-sh/uv/0.14.0/LICENSE-APACHE /opt/taskonaut/legal/uv/LICENSE-APACHE
# Trivy reads pip's vendored set from pip/_vendor/vendor.txt. pip 26.3.1 declares
# msgpack 1.2.4 and urllib3 2.8.0; its setuptools 70.3.0 row stays a vendor pin.
RUN python3 -c 'import json, subprocess; from pathlib import Path; v = subprocess.check_output(["uv", "--version"], text=True).split()[1]; assert v == "0.14.0", "Review uv legal inputs for the approved owner version"; Path("/opt/taskonaut/legal/uv/source.json").write_text(json.dumps({"version": v, "source": "https://github.com/astral-sh/uv/tree/" + v}))' \
    && pip install --no-cache-dir pip==26.3.1 pydantic==2.14.4 pytest pillow==13.0.0 websockify==0.13.0 playwright==1.66.1 'PyJWT[crypto]==2.15.1'
COPY server/native/src/taskonaut/runner_contracts.py server/native/src/taskonaut/runner_service.py server/native/src/taskonaut/runner_auth.py server/native/src/taskonaut/runner_preparation.py /opt/taskonaut/python/taskonaut/
COPY server/native/desktop.py server/native/browser_guest.py server/native/browser_driver.py server/native/ocu_guest.py server/native/code_intelligence.py /opt/taskonaut/helpers/
COPY server/native/ocu_python/ /opt/taskonaut/helpers/ocu_python/
COPY images/runner/metadata.py images/runner/start.py /opt/taskonaut/
COPY server/native/skills /opt/taskonaut/skills
COPY LICENSE /opt/taskonaut/legal/Harness-LICENSE
COPY NOTICE /opt/taskonaut/legal/Harness-NOTICE
COPY server/LICENSE /opt/taskonaut/legal/Upstream-server-LICENSE
COPY server/UPSTREAM.toml /opt/taskonaut/legal/UPSTREAM.toml
ARG VERSION=""
ARG TASKONAUT_SOURCE_URL
ARG TASKONAUT_BUILD_SHA
RUN test -n "$TASKONAUT_BUILD_SHA" && test -n "$TASKONAUT_SOURCE_URL" \
    && printf '%s\n' "$TASKONAUT_BUILD_SHA" > /opt/taskonaut/build-revision \
    && python3 /opt/taskonaut/metadata.py write \
    && useradd --uid 10000 --user-group --create-home taskonaut \
    && mkdir -p /workspace /var/lib/taskonaut-runtime /var/cache/taskonaut /opt/taskonaut/helpers \
    && chown taskonaut:taskonaut /workspace /var/cache/taskonaut \
    && chmod 0755 /var/cache/taskonaut && chmod 0700 /var/lib/taskonaut-runtime \
    && chmod 0755 /opt/taskonaut/legal /opt/taskonaut/legal/uv /opt/taskonaut/legal/open-computer-use \
    && chmod -R go-w /opt/taskonaut
LABEL org.opencontainers.image.title="Taskonaut prepared runner" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.source="${TASKONAUT_SOURCE_URL}" \
      org.opencontainers.image.revision="${TASKONAUT_BUILD_SHA}"
ENV PYTHONPATH=/opt/taskonaut/python:/opt/taskonaut/helpers PYTHONDONTWRITEBYTECODE=1 HOME=/home/taskonaut \
    DISPLAY=:99 DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/taskonaut-dbus XDG_RUNTIME_DIR=/tmp/taskonaut-xdg NO_AT_BRIDGE=0 GTK_A11Y=always
WORKDIR /workspace
EXPOSE 8080
# The runner supervisor starts as container UID 0 and drops privileges per job.
# Trivy checks the Dockerfile alone and cannot see the Kubernetes runtime policy.
# trivy:ignore:DS-0002
USER 0
ENTRYPOINT ["python3", "-I", "/opt/taskonaut/start.py"]
