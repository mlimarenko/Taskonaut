"""Write or verify the digest of the exact installed immutable helpers."""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path("/opt/taskonaut")


def metadata():
    digest = hashlib.sha256()
    for path in sorted((ROOT / "helpers").rglob("*")):
        if path.is_file():
            name = path.relative_to(ROOT / "helpers").as_posix().encode()
            content = path.read_bytes()
            digest.update(len(name).to_bytes(8, "big") + name)
            digest.update(len(content).to_bytes(8, "big") + content)
    service_digest = hashlib.sha256()
    for path in sorted((ROOT / "python" / "taskonaut").glob("*.py")):
        name = path.name.encode()
        content = path.read_bytes()
        service_digest.update(len(name).to_bytes(8, "big") + name)
        service_digest.update(len(content).to_bytes(8, "big") + content)
    return {
        "source_sha": (ROOT / "build-revision").read_text().strip(),
        "helpers_sha256": digest.hexdigest(),
        "service_sha256": service_digest.hexdigest(),
    }


if __name__ == "__main__":
    path = ROOT / "build-metadata.json"
    if sys.argv[1:] == ["write"]:
        path.write_text(json.dumps(metadata(), sort_keys=True) + "\n")
    elif sys.argv[1:] == ["verify"]:
        if json.loads(path.read_text()) != metadata():
            raise SystemExit("Runner source/helper metadata mismatch")
    else:
        raise SystemExit("Expected write or verify")
