"""Exercise the exact built image without external network or real credentials."""

import base64
import hashlib
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

OPEN_COMPUTER_USE_VERSION = "1.1.7"
OPEN_COMPUTER_USE_COMMIT = "375f19f37d1430764fe6bbea78c54c4fdfb4e3da"
OPEN_COMPUTER_USE_GO = "go1.27.5"


def main():
    if sys.version_info[:3] != (3, 15, 3):
        raise RuntimeError("Prepared runner image requires CPython 3.15.3")
    subprocess.run([sys.executable, "-I", "/opt/taskonaut/metadata.py", "verify"], check=True)
    metadata = json.loads(Path("/opt/taskonaut/build-metadata.json").read_text())
    for name in (
        "Harness-LICENSE",
        "Harness-NOTICE",
        "Upstream-server-LICENSE",
        "UPSTREAM.toml",
        "uv/LICENSE-MIT",
        "uv/LICENSE-APACHE",
        "open-computer-use/LICENSE",
        "open-computer-use/source.json",
    ):
        assert (Path("/opt/taskonaut/legal") / name).read_bytes().strip()
    package = json.loads(
        Path("/opt/taskonaut/tools/node_modules/open-computer-use/package.json").read_text()
    )
    provenance = json.loads(
        Path("/opt/taskonaut/legal/open-computer-use/source.json").read_text()
    )
    assert package["version"] == OPEN_COMPUTER_USE_VERSION
    assert provenance["npm_package"] == f"open-computer-use@{OPEN_COMPUTER_USE_VERSION}"
    assert provenance["source"] == (
        f"https://github.com/iFurySt/open-computer-use/tree/{OPEN_COMPUTER_USE_COMMIT}"
    )
    assert provenance["compiler"] == OPEN_COMPUTER_USE_GO
    assert provenance["license"] == "MIT"
    for command in (
        ["node", "--version"],
        ["npm", "--version"],
        ["uvx", "--version"],
        ["ocu", "--help"],
    ):
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
    identity = {
        "runner_id": "image-probe",
        "scope": {"actor_id": "image-probe", "workspace_key": "0" * 64},
        "image": "example.invalid/runner@sha256:" + "0" * 64,
        "source_sha": metadata["source_sha"],
        "storage_id": "image-probe",
        "helpers_sha256": metadata["helpers_sha256"],
    }
    identity_json = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    config = Path("/etc/taskonaut")
    config.mkdir(exist_ok=True)
    (config / "runner-identity.json").write_text(identity_json)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    public.pop("key_ops", None)
    public.update(kid="image-probe", alg="RS256", use="sig")
    issuer, subject = "https://image-probe.invalid", "system:serviceaccount:probe:worker"
    (config / "runner-authority.json").write_text(
        json.dumps({"issuer": issuer, "subject": subject, "jwks": {"keys": [public]}})
    )
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": issuer,
            "sub": subject,
            "aud": ["taskonaut-runner-control"],
            "iat": now,
            "nbf": now,
            "exp": now + 600,
        },
        key,
        algorithm="RS256",
        headers={"kid": "image-probe"},
    )
    journal = Path("/var/lib/taskonaut-runtime")
    (journal / "storage-id").write_text("image-probe\n")
    (journal / "storage-id").chmod(0o600)
    process = subprocess.Popen([sys.executable, "-I", "/opt/taskonaut/start.py", "--mode", "shell"])
    headers = {
        "Authorization": "Bearer " + token,
        "X-Taskonaut-Runner-Identity": hashlib.sha256(identity_json.encode()).hexdigest(),
        "Content-Type": "application/json",
    }

    def request(path, body):
        req = urllib.request.Request(
            "http://127.0.0.1:8080" + path, data=json.dumps(body).encode(), headers=headers
        )
        with urllib.request.urlopen(req, timeout=2) as response:
            return json.load(response)

    try:
        deadline = time.monotonic() + 20
        while True:
            if process.poll() is not None:
                raise RuntimeError("Runner exited before readiness")
            try:
                health = request("/health", {})
                break
            except urllib.error.URLError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Runner readiness timed out") from None
                time.sleep(0.1)
        assert health == {**identity, "mode": "shell", "status": "ready", "protocol": 2}, health
        body = {
            "identity": identity,
            "mode": "shell",
            "id": "a" * 32,
            "command": ["id", "-u"],
            "env": {},
            "timeout": 5,
        }
        request("/command", body)
        while True:
            result = request(
                "/command/read", {"identity": identity, "mode": "shell", "id": "a" * 32}
            )
            if result["state"] == "done":
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Runner command timed out")
            time.sleep(0.1)
        assert result["exit_code"] == 0 and base64.b64decode(result["stdout"]) == b"10000\n", result
    finally:
        process.terminate()
        process.wait(timeout=10)
    print("Exact-image source/helpers, legal inventory, authenticated health and command passed")


if __name__ == "__main__":
    main()
