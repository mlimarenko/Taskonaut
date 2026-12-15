"""Create a release bundle from an explicit deployment-file allowlist."""

from __future__ import annotations

import argparse
import gzip
import io
import json
import re
import tarfile
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

NOTICES = (
    ("LICENSE", "LICENSE"),
    ("../LICENSE", "notices/Harness-LICENSE"),
    ("../NOTICE", "notices/Harness-NOTICE"),
    ("UPSTREAM.toml", "UPSTREAM.toml"),
    ("frontend/components/ui/LICENSE", "notices/shadcn/LICENSE"),
    ("app/sandboxes/proto/LICENSE", "notices/sandbox-proto/LICENSE"),
    ("native/src/taskonaut/static/THIRD-PARTY-LICENSES.json", "notices/THIRD-PARTY-LICENSES.json"),
)

FILES = (
    ".env.example", ".gitignore", "README.md", "compose.common.yaml", "compose.yaml",
    "compose.split.yaml", "compose.runner.yaml", "compose.bundled.yaml", "error-reporting-dsn",
    "compose.checks.yaml", "checks/pool.py", "checks/container_job.py", "checks/taskonaut-checks.service",
    "runner-storage.sh", "compose.temporal.yaml", "nginx.standalone.conf",
    "nginx.split.conf", "temporal-databases.sql", "temporal-dynamic.yaml", "temporal-schema.sh", "upgrade.sh", "taskonaut.sh",
)


def build(source: Path, output: Path, image: str, revision: str, source_url: str) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*(?::[0-9]+)?(?:/[a-z0-9][a-z0-9._-]*)*:[0-9]+\.[0-9]+\.[0-9]+(?:[.-][A-Za-z0-9][A-Za-z0-9.-]*)?", image):
        raise ValueError("Supply a versioned tag-only image reference.")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Supply the full release revision.")
    try:
        url = urlsplit(source_url)
        valid_source = (
            url.scheme == "https" and url.hostname and url.path not in ("", "/")
            and (url.port is None or 0 < url.port <= 65535)
            and not url.username and not url.password
            and not url.query and not url.fragment and not re.search(r"[\x00-\x20\x7f]", source_url)
        )
    except ValueError:
        valid_source = False
    if not valid_source:
        raise ValueError("Supply an HTTPS project source URL without credentials, query or fragment.")
    repository = source.parent.parent
    inputs = [(source / name, name) for name in FILES]
    inputs.extend((repository / path, name) for path, name in NOTICES)
    contents = []
    for path, name in inputs:
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Missing release input: {name}")
        content = path.read_bytes()
        if name == ".env.example":
            content = content.replace(b"TASKONAUT_IMAGE=\n", f"TASKONAUT_IMAGE={image}\n".encode(), 1)
        contents.append((name, content))
    upstream = tomllib.loads((repository / "UPSTREAM.toml").read_text(encoding="utf-8"))
    release = {
        "image": image, "revision": revision, "source": source_url,
        "upstream": {"source": upstream["source"], "revision": upstream["revision"]},
    }
    contents.extend((
        ("image.txt", (image + "\n").encode()),
        ("release.json", (json.dumps(release, sort_keys=True) + "\n").encode()),
    ))
    output.parent.mkdir(parents=True, exist_ok=True)
    # Exclude output names and wall-clock time from the gzip header.
    with (
        output.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as archive,
    ):
        for name, content in contents:
            info = tarfile.TarInfo(f"taskonaut-docker/{name}")
            info.size = len(content)
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            archive.addfile(info, io.BytesIO(content))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(Path(__file__).resolve().parents[1] / "deploy/docker", args.output, args.image, args.revision, args.source_url)


if __name__ == "__main__":
    main()
