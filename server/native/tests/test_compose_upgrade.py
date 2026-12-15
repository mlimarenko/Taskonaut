"""Exercise the packaged upgrade entrypoint without touching a Docker host."""
import importlib.util
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[2] / "deploy/docker"
DIGEST = "sha256:" + "a" * 64
REVISION = "b" * 40
TAG = "registry.example/taskonaut:1.2.3-rc.1"
ID = "sha256:" + "c" * 64

DOCKER = r'''#!/usr/bin/env python3
import os, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ["DOCKER_LOG"]).parent
with open(os.environ["DOCKER_LOG"], "a") as log:
    log.write(" ".join(args) + " | image=" + os.environ.get("TASKONAUT_IMAGE", "") +
              " policy=" + os.environ.get("TASKONAUT_PULL_POLICY", "") + "\n")
if args[:3] == ["compose", "version", "--short"]:
    print("2.30.0")
elif args[0] == "pull":
    print("Digest: " + os.environ["ACTUAL_DIGEST"])
elif args[:2] == ["image", "inspect"]:
    print(os.environ.get("DIGEST_IMAGE_ID", os.environ["IMAGE_ID"]) if "@" in args[-1] else os.environ["IMAGE_ID"])
elif args[0] == "run":
    print(os.environ["REVISION"])
elif args[0] == "inspect":
    fmt, container = args[2], args[3]
    service = container.removeprefix("cid")
    if fmt == "{{.Image}}":
        print(("sha256:" + "f" * 64) if service == os.environ.get("SWAP_SERVICE", "").replace("-", "") else os.environ["IMAGE_ID"])
    elif fmt == "{{.Config.Image}}":
        print("wrong:1.2.3" if os.environ.get("WRONG_CONFIG") else os.environ["CANDIDATE"])
    elif fmt == "{{.State.Status}}":
        print("created")
    else:
        print("running:starting" if os.environ.get("WAIT_HEALTH") and not (root / ("healthy-" + container)).exists()
              else "running:healthy")
elif args[0] == "start":
    print(args[1])
elif args[0] == "events":
    if args[args.index("--format") + 1] != "{{.Action}}":
        sys.exit(4)
    container = args[args.index("--filter") + 1].split("=", 1)[1]
    if os.environ["WAIT_HEALTH"] == "healthy":
        (root / ("healthy-" + container)).touch()
        print("health_status: healthy")
    elif os.environ["WAIT_HEALTH"] == "unhealthy":
        print("health_status: unhealthy")
elif args[0] == "compose":
    if "run" in args and "--pull" in args:
        sys.exit(2)
    if "run" in args and os.environ.get("TASKONAUT_PULL_POLICY") != "never":
        sys.exit(3)
    if "config" in args:
        print("setup\napp\nproxy" if os.environ.get("STANDALONE") else
              "setup\ncoordinator\nbroker\napi\nworker\nproxy\nrunner-signer\nrunner")
    elif "exec" in args:
        print("a" * 40)
    elif "up" in args and "--no-start" in args:
        (root / "service").write_text(args[-1])
    elif "ps" in args:
        print("cid" + args[-1].replace("-", ""))
'''


class ComposeUpgrade(unittest.TestCase):
    def run_upgrade(self, actual_digest, revision=REVISION, swap_service="", tag=TAG, wait_health="",
                    wrong_config="", digest_image_id=ID, standalone=""):
        # CI puts TMPDIR on a noexec mount to speed up database fixtures.
        with tempfile.TemporaryDirectory(prefix="compose-upgrade-", dir="/tmp") as tmp:
            root = Path(tmp)
            for name in ("taskonaut.sh", "upgrade.sh"):
                shutil.copy(PACKAGE / name, root / name)
            docker = root / "docker"
            docker.write_text(DOCKER)
            docker.chmod(0o755)
            self.assertTrue(os.access(docker, os.X_OK), "The Docker test executable is not runnable.")
            original = ("COMPOSE_FILE=compose.split.yaml:compose.runner.yaml\n"
                        "COMPOSE_PROJECT_NAME=example\nTASKONAUT_STATE_VOLUME=example-state\n"
                        "TASKONAUT_IMAGE=registry.example/taskonaut:1.2.2\n"
                        "TASKONAUT_RUNNER_IMAGE=registry.example/runner@sha256:" + "d" * 64 + "\n"
                        "TASKONAUT_INSTALLATION_ID=example\nTASKONAUT_RUNNER_CAPACITY=[]\n")
            (root / ".env").write_text(original)
            env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", DOCKER_LOG=str(root / "log"),
                       IMAGE_ID=ID, ACTUAL_DIGEST=actual_digest, REVISION=revision,
                       SWAP_SERVICE=swap_service, CANDIDATE=tag, WAIT_HEALTH=wait_health,
                       WRONG_CONFIG=wrong_config, DIGEST_IMAGE_ID=digest_image_id, STANDALONE=standalone)
            result = subprocess.run(["sh", str(root / "taskonaut.sh"), "upgrade", tag, DIGEST, REVISION],
                                    env=env, text=True, capture_output=True, check=False, timeout=30)
            self.assertTrue((root / "log").is_file(), result.stderr or "The Docker test executable was not called.")
            return result, (root / "log").read_text(), (root / ".env").read_text(), original

    def test_digest_mismatch_has_no_state_effects(self):
        result, log, final, original = self.run_upgrade("sha256:" + "e" * 64)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("digest does not match", result.stderr)
        self.assertEqual(final, original)
        self.assertNotIn("compose stop", log)
        self.assertNotIn("compose run", log)
        self.assertNotIn("compose up", log)

    def test_revision_mismatch_has_no_state_effects(self):
        result, log, final, original = self.run_upgrade(DIGEST, "f" * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("source SHA does not match", result.stderr)
        self.assertEqual(final, original)
        self.assertNotIn("compose stop", log)
        self.assertNotIn("compose run", log)

    def test_digest_reference_with_different_image_is_rejected(self):
        result, log, final, original = self.run_upgrade(DIGEST, digest_image_id="sha256:" + "f" * 64)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("digest does not match", result.stderr)
        self.assertEqual(final, original)
        self.assertNotIn("compose stop", log)
        self.assertNotIn("compose run", log)

    def test_server_only_upgrade_checks_signer_and_preserves_runner(self):
        result, log, final, original = self.run_upgrade(DIGEST)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("TASKONAUT_IMAGE=" + TAG + "\n", final)
        self.assertIn(next(line for line in original.splitlines() if line.startswith("TASKONAUT_RUNNER_IMAGE=")), final)
        self.assertIn("up --pull never --no-start --no-deps --force-recreate runner-signer", log)
        self.assertIn("ps --all --quiet runner-signer", log)
        for service in ("runner-signer", "coordinator", "broker", "api", "worker"):
            identity = "inspect --format {{.Config.Image}} cid" + service.replace("-", "")
            start = "start cid" + service.replace("-", "")
            self.assertLess(log.index(identity), log.index(start))
        for line in log.splitlines():
            if line.startswith("compose run "):
                self.assertNotIn("--pull", line)
                self.assertIn("policy=never", line)
        self.assertIn("begin-upgrade", log)
        self.assertIn("apply-upgrade", log)
        self.assertIn("resume", log)
        self.assertNotIn("--wait runner\n", log)

    def test_tag_swap_during_create_never_starts_that_service(self):
        for service in ("runner-signer", "coordinator", "broker", "api", "worker"):
            with self.subTest(service=service):
                result, log, _, _ = self.run_upgrade(DIGEST, swap_service=service)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Unexpected image identity for " + service, result.stderr)
                self.assertNotIn("start cid" + service.replace("-", ""), log)
                self.assertNotIn("resume", log)
                self.assertNotIn("--wait proxy", log)

    def test_wrong_config_image_is_not_started(self):
        result, log, _, _ = self.run_upgrade(DIGEST, wrong_config="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unexpected image identity for runner-signer", result.stderr)
        self.assertNotIn("start cidrunnersigner", log)
        self.assertNotIn("resume", log)

    def test_standalone_maintenance_uses_supported_run_flags(self):
        result, log, _, _ = self.run_upgrade(DIGEST, standalone="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("standalone-upgrade", log)
        self.assertIn("run --rm --no-deps setup", log)
        self.assertNotIn("compose run --pull", log)
        self.assertLess(log.index("inspect --format {{.Config.Image}} cidapp"), log.index("start cidapp"))

    def test_docker_hub_digest_reference_is_inspected_by_id(self):
        tag = "docker.io/example/taskonaut:1.2.3-rc.1"
        result, log, _, _ = self.run_upgrade(DIGEST, tag=tag)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("image inspect --format {{.Id}} docker.io/example/taskonaut@" + DIGEST, log)

    def test_waits_for_health_events_and_fails_closed(self):
        result, log, _, _ = self.run_upgrade(DIGEST, wait_health="healthy")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("events --since", log)
        result, log, _, _ = self.run_upgrade(DIGEST, wait_health="unhealthy")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Health check failed or timed out", result.stderr)
        self.assertNotIn("resume", log)

    def test_bundle_references_version_tags_only(self):
        spec = importlib.util.spec_from_file_location(
            "bundle", PACKAGE.parents[1] / "scripts/build_docker_bundle.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "server/deploy/docker"
            source.mkdir(parents=True)
            for name in module.FILES:
                (source / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(PACKAGE / name, source / name)
            for path, _ in module.NOTICES:
                target = root / "server" / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('source = "https://example.com/upstream"\nrevision = "abc"\n'
                                  if path == "UPSTREAM.toml" else "notice")
            for tag in (TAG, "registry.example/taskonaut:1.2.3"):
                archive = root / "bundle.tar.gz"
                module.build(source, archive, tag, REVISION, "https://example.com/project")
                with tarfile.open(archive) as bundle:
                    self.assertEqual(bundle.extractfile("taskonaut-docker/image.txt").read().decode(), tag + "\n")
            with self.assertRaises(ValueError):
                module.build(source, archive, TAG + "@" + DIGEST, REVISION, "https://example.com/project")


if __name__ == "__main__":
    unittest.main()
