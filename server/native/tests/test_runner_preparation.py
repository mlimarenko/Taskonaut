import errno
import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import taskonaut.runner_preparation as preparation
from taskonaut.runner_contracts import (
    PreparedDesktopSlot,
    PreparedRunnerSlot,
    RunnerScope,
    identity_digest,
    slot_digest,
)
from taskonaut.runner_preparation import Assignment, apply_recovery, prepare, recovery_plan, validate
from taskonaut.runner_service import DesktopLifecycle, Runtime, SlotRuntime, make_server


def slot():
    return PreparedRunnerSlot(runner_id="slot", image="image@sha256:" + "a" * 64,
                              source_sha="b" * 40, storage_id="storage", helpers_sha256="c" * 64,
                              shell_url="http://runner.example", projects_id="projects",
                              home_id="home", journal_id="journal", downloads_id="downloads")


class Authority:
    def verify(self, token):
        if token != "valid":
            raise ValueError("Invalid token")
        return time.time() + 60


@unittest.skipUnless(os.geteuid() == 0, "storage ownership tests require root")
class PreparationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        os.chmod(self.temp.name, 0o755)
        self.paths = [Path(self.temp.name) / name for name in ("projects", "home", "journal", "downloads")]
        for path in self.paths:
            path.mkdir(mode=0o700)
        for path in (self.paths[0], self.paths[1], self.paths[3]):
            os.chown(path, 10000, 10000)
        self.slot = slot()
        self.identity = self.slot.identity_for(RunnerScope(actor_id="actor", workspace_key="d" * 64)).identity
        self.body = {"slot": self.slot.model_dump(), "identity": self.identity.model_dump(), "reservation_id": "e" * 64}

    def _boundary_fixture(self):
        prepare(self.slot, *self.paths)
        Assignment(self.slot, *self.paths).access(self.body, create=True)
        restored = [Path(self.temp.name) / f"boundary-{index}" for index in range(4)]
        for source, target in zip(self.paths, restored, strict=True):
            shutil.copytree(source, target)
        for path in (restored[0], restored[1], restored[3]):
            os.chown(path, 10000, 10000)
        info = Path(self.temp.name).stat()
        storage = json.dumps({"path": self.temp.name, "physical": [info.st_dev, info.st_ino],
                              "evidence": "accepted boundary"}).encode()
        fence = b"accepted fence"
        kwargs = {"recovery_id": "f" * 64, "backup_manifest_sha256": "a" * 64, "assignment": self.body,
                  "fencing_receipt": fence, "fencing_sha256": hashlib.sha256(fence).hexdigest(),
                  "storage_receipt": storage, "storage_sha256": hashlib.sha256(storage).hexdigest()}
        plan = recovery_plan(self.slot, *restored, **kwargs)
        return restored, kwargs, plan

    @staticmethod
    def _boundary_predecessor(hashes, depth, pad=0):
        state = None
        for index in range(depth):
            old = {**hashes, **({"x" * pad: "b" * 64} if pad and state is None else {})}
            current = {"recovery_id": f"{index + 1:064x}", "plan_sha256": "c" * 64,
                       "old_receipt_sha256": old, "new_receipt_sha256": hashes, "status": "completed"}
            if state is not None:
                current.update(predecessor=state, predecessor_sha256=preparation._sha(preparation._encoded(state)))
            state = current
        return state

    @staticmethod
    def _boundary_plan(plan, predecessor):
        unsigned = {key: value for key, value in plan.items() if key != "plan_sha256"}
        unsigned.update(predecessor=predecessor, predecessor_sha256=preparation._sha(preparation._encoded(predecessor)))
        return {**unsigned, "plan_sha256": preparation._sha(preparation._encoded(unsigned))}

    def test_recovery_chain_depth_is_checked_before_any_write_and_retry_remains_safe(self):
        roots, kwargs, original_plan = self._boundary_fixture()
        hashes = original_plan["old_receipt_sha256"]
        allowed = self._boundary_predecessor(hashes, 255)
        rejected = self._boundary_predecessor(hashes, 256)
        state_path = roots[2] / "recovery.json"
        preparation._create(state_path, preparation._encoded(rejected))
        before = state_path.read_bytes()
        with self.assertRaises(ValueError):
            recovery_plan(self.slot, *roots, **kwargs, predecessor_sha256=preparation._sha(before))
        forged = self._boundary_plan(original_plan, rejected)
        args = {"plan": forged, "accept_plan_sha256": forged["plan_sha256"],
                "fencing_receipt": kwargs["fencing_receipt"], "storage_receipt": kwargs["storage_receipt"]}
        with patch.object(preparation, "_replace") as write, self.assertRaises(PermissionError):
            apply_recovery(self.slot, *roots, **args)
        write.assert_not_called()
        self.assertEqual(state_path.read_bytes(), before)
        state_path.write_bytes(preparation._encoded(allowed))
        plan = recovery_plan(self.slot, *roots, **kwargs, predecessor_sha256=preparation._sha(state_path.read_bytes()))
        args.update(plan=plan, accept_plan_sha256=plan["plan_sha256"])
        original = preparation._replace

        def interrupt(path, data):
            original(path, data)
            raise OSError(errno.EDQUOT, "injected")

        with patch.object(preparation, "_replace", side_effect=interrupt), self.assertRaises(OSError):
            apply_recovery(self.slot, *roots, **args)
        with self.assertRaises(PermissionError):
            validate(self.slot, *roots)
        apply_recovery(self.slot, *roots, **args)
        validate(self.slot, *roots)
        self.assertEqual(Assignment(self.slot, *roots).load(), self.identity)

    def test_recovery_journal_size_is_checked_before_any_write_at_exact_limit(self):
        roots, kwargs, original_plan = self._boundary_fixture()
        hashes = original_plan["old_receipt_sha256"]
        sample = self._boundary_predecessor(hashes, 1, 1)
        sample_plan = self._boundary_plan(original_plan, sample)
        completed = {"recovery_id": sample_plan["recovery_id"], "plan_sha256": sample_plan["plan_sha256"],
                     "old_receipt_sha256": hashes, "new_receipt_sha256": hashes, "status": "completed",
                     "predecessor": sample, "predecessor_sha256": sample_plan["predecessor_sha256"]}
        padding = 1 + preparation.PRIVATE_RECEIPT_LIMIT - len(preparation._encoded(completed))
        self.assertGreater(padding, 1)
        allowed = self._boundary_predecessor(hashes, 1, padding)
        rejected = self._boundary_predecessor(hashes, 1, padding + 1)
        state_path = roots[2] / "recovery.json"
        preparation._create(state_path, preparation._encoded(rejected))
        before = state_path.read_bytes()
        with self.assertRaises(ValueError):
            recovery_plan(self.slot, *roots, **kwargs, predecessor_sha256=preparation._sha(before))
        forged = self._boundary_plan(original_plan, rejected)
        args = {"plan": forged, "accept_plan_sha256": forged["plan_sha256"],
                "fencing_receipt": kwargs["fencing_receipt"], "storage_receipt": kwargs["storage_receipt"]}
        with patch.object(preparation, "_replace") as write, self.assertRaises(PermissionError):
            apply_recovery(self.slot, *roots, **args)
        write.assert_not_called()
        self.assertEqual(state_path.read_bytes(), before)
        state_path.write_bytes(preparation._encoded(allowed))
        plan = recovery_plan(self.slot, *roots, **kwargs, predecessor_sha256=preparation._sha(state_path.read_bytes()))
        args.update(plan=plan, accept_plan_sha256=plan["plan_sha256"])
        apply_recovery(self.slot, *roots, **args)
        self.assertEqual(len(state_path.read_bytes()), preparation.PRIVATE_RECEIPT_LIMIT)
        validate(self.slot, *roots)

    def test_preparation_and_assignment_restart(self):
        prepare(self.slot, *self.paths)
        with self.assertRaises(ValueError):
            prepare(self.slot, *self.paths)
        assignment = Assignment(self.slot, *self.paths)
        self.assertEqual(assignment.access(self.body, create=False)["status"], "unassigned")
        ready = assignment.access(self.body, create=True)
        self.assertEqual(ready, assignment.access(self.body, create=True))
        with self.assertRaises(PermissionError):
            assignment.access({**self.body, "reservation_id": "f" * 64}, create=True)
        other_identity = self.slot.identity_for(RunnerScope(actor_id="other", workspace_key="d" * 64)).identity
        with self.assertRaises(PermissionError):
            assignment.access({**self.body, "identity": other_identity.model_dump()}, create=True)
        with self.assertRaises(PermissionError):
            assignment.access({**self.body, "slot": {**self.body["slot"], "storage_id": "other"}}, create=True)
        self.assertEqual(Assignment(self.slot, *self.paths).load(), self.identity)
        marker = self.paths[0] / ".taskonaut-prepared-slot" / "receipt.json"
        marker.write_text("damaged")
        with self.assertRaises(PermissionError):
            Assignment(self.slot, *self.paths)

    def test_invalid_recovery_state_is_rejected_during_admission(self):
        prepare(self.slot, *self.paths)
        state = self.paths[2] / "recovery.json"
        preparation._create(state, b"null\n")
        with self.assertRaises(PermissionError):
            validate(self.slot, *self.paths)
        state.write_bytes(b"{}\n")
        with self.assertRaises(PermissionError):
            validate(self.slot, *self.paths)

    def test_recovery_plan_is_read_only_and_binds_restored_state(self):
        prepare(self.slot, *self.paths)
        Assignment(self.slot, *self.paths).access(self.body, create=True)
        restored = [Path(self.temp.name) / (path.name + "-restored") for path in self.paths]
        for source, destination in zip(self.paths, restored, strict=True):
            shutil.copytree(source, destination)
        for path in (restored[0], restored[1], restored[3]):
            os.chown(path, 10000, 10000)
        info = Path(self.temp.name).stat()
        storage = json.dumps({"path": self.temp.name, "physical": [info.st_dev, info.st_ino],
                              "evidence": "operator-accepted-boundary"}).encode()
        fence = b"operator-accepted-fence"
        def digest(data):
            return hashlib.sha256(data).hexdigest()
        kwargs = {"recovery_id": "1" * 64, "backup_manifest_sha256": "2" * 64, "assignment": self.body,
                  "fencing_receipt": fence, "fencing_sha256": digest(fence),
                  "storage_receipt": storage, "storage_sha256": digest(storage)}
        before = (restored[2] / "preparation.json").read_bytes()
        plan = recovery_plan(self.slot, *restored, **kwargs)
        self.assertEqual(before, (restored[2] / "preparation.json").read_bytes())
        self.assertEqual(plan, recovery_plan(self.slot, *restored, **kwargs))
        self.assertNotEqual(plan["old_physical"], plan["new_physical"])
        self.assertEqual(plan["assignment"], self.body)
        with self.assertRaises(PermissionError):
            validate(self.slot, *restored)
        with self.assertRaises(PermissionError):
            recovery_plan(self.slot, *self.paths, **kwargs)
        with self.assertRaises(PermissionError):
            recovery_plan(self.slot, *restored, **{**kwargs, "fencing_sha256": "0" * 64})
        with self.assertRaises(PermissionError):
            recovery_plan(self.slot, *restored, **{**kwargs, "assignment": {**self.body, "reservation_id": "f" * 64}})
        changed_slot = self.slot.model_copy(update={"source_sha": "a" * 40})
        with self.assertRaises(PermissionError):
            recovery_plan(changed_slot, *restored, **kwargs)
        with self.assertRaises(ValueError):
            recovery_plan(self.slot, restored[0], restored[0], restored[2], restored[3], **kwargs)
        bad_storage = json.dumps({"path": self.temp.name, "physical": [info.st_dev, info.st_ino + 1],
                                  "evidence": "operator-accepted-boundary"}).encode()
        with self.assertRaises(PermissionError):
            recovery_plan(self.slot, *restored, **{**kwargs, "storage_receipt": bad_storage,
                                                   "storage_sha256": digest(bad_storage)})
        paired = self.slot.model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.example", home_id="desktop-home", journal_id="desktop-journal")})
        with self.assertRaises(ValueError):
            recovery_plan(paired, *restored, **kwargs)
        (restored[2] / "assignment.pending").touch(mode=0o600)
        with self.assertRaises(PermissionError):
            recovery_plan(self.slot, *restored, **kwargs)

    def test_recovery_apply_resumes_each_boundary_and_preserves_journal(self):
        prepare(self.slot, *self.paths)
        Assignment(self.slot, *self.paths).access(self.body, create=True)
        (self.paths[2] / "command-receipt").write_bytes(b"retained command")
        info = Path(self.temp.name).stat()
        storage = json.dumps({"path": self.temp.name, "physical": [info.st_dev, info.st_ino],
                              "evidence": "accepted boundary"}).encode()
        fence = b"accepted old workload fence"
        for stop in range(1, 7):
            with self.subTest(stop=stop):
                restored = [Path(self.temp.name) / f"{path.name}-{stop}" for path in self.paths]
                for source, destination in zip(self.paths, restored, strict=True):
                    shutil.copytree(source, destination)
                for path in (restored[0], restored[1], restored[3]):
                    os.chown(path, 10000, 10000)
                plan = recovery_plan(self.slot, *restored, recovery_id="1" * 64,
                                     backup_manifest_sha256="2" * 64, assignment=self.body,
                                     fencing_receipt=fence, fencing_sha256=hashlib.sha256(fence).hexdigest(),
                                     storage_receipt=storage, storage_sha256=hashlib.sha256(storage).hexdigest())
                args = {"plan": plan, "accept_plan_sha256": plan["plan_sha256"],
                        "fencing_receipt": fence, "storage_receipt": storage}
                with self.assertRaises((PermissionError, ValueError)):
                    apply_recovery(self.slot, *restored, **{**args, "accept_plan_sha256": "0" * 64})
                self.assertFalse((restored[2] / "recovery.json").exists())
                with self.assertRaises(PermissionError):
                    apply_recovery(self.slot, *restored, **{**args, "fencing_receipt": b"changed"})
                with self.assertRaises(PermissionError):
                    apply_recovery(self.slot, *restored, **{**args, "storage_receipt": b"changed"})
                with self.assertRaises(PermissionError):
                    apply_recovery(self.slot.model_copy(update={"source_sha": "a" * 40}), *restored, **args)
                with self.assertRaises(PermissionError):
                    apply_recovery(self.slot, *restored, **{**args, "plan": {**plan, "image": "changed"}})
                if stop == 1:
                    for code in (errno.ENOSPC, errno.EDQUOT):
                        with (patch.object(preparation.os, "fsync", side_effect=OSError(code, "injected")),
                              self.assertRaises(OSError)):
                            apply_recovery(self.slot, *restored, **args)
                        self.assertFalse((restored[2] / "recovery.json").exists())
                        with self.assertRaises(PermissionError):
                            validate(self.slot, *restored)
                    saved = restored[0].with_name("saved-root")
                    restored[0].rename(saved)
                    restored[0].mkdir(mode=0o700)
                    os.chown(restored[0], 10000, 10000)
                    with self.assertRaises(PermissionError):
                        apply_recovery(self.slot, *restored, **args)
                    restored[0].rmdir()
                    saved.rename(restored[0])
                    marker = restored[1] / ".taskonaut-prepared-slot" / "receipt.json"
                    marker_data = marker.read_bytes()
                    marker.write_bytes(b"corrupt")
                    with self.assertRaises(PermissionError):
                        apply_recovery(self.slot, *restored, **args)
                    marker.write_bytes(marker_data)
                original = preparation._replace
                calls = 0

                def interrupted(path, data, original=original, stop=stop):
                    nonlocal calls
                    original(path, data)
                    calls += 1
                    if calls == stop:
                        raise OSError(errno.ENOSPC if stop % 2 else errno.EDQUOT, "injected interruption")

                with patch.object(preparation, "_replace", side_effect=interrupted), self.assertRaises(OSError):
                    apply_recovery(self.slot, *restored, **args)
                if stop < 6:
                    with self.assertRaises(PermissionError):
                        validate(self.slot, *restored)
                    conflict = {**plan, "recovery_id": "3" * 64}
                    conflict["plan_sha256"] = preparation._sha(preparation._encoded(
                        {key: value for key, value in conflict.items() if key != "plan_sha256"}))
                    with self.assertRaises(PermissionError):
                        apply_recovery(self.slot, *restored, **{**args, "plan": conflict,
                                                               "accept_plan_sha256": conflict["plan_sha256"]})
                if stop == 5:
                    directory = Path(self.temp.name)
                    for name, data in (("slot.json", self.slot.model_dump_json().encode()),
                                       ("plan.json", json.dumps(plan).encode()), ("fence", fence),
                                       ("boundary", storage)):
                        (directory / name).write_bytes(data)
                    command = [sys.executable, "-m", "taskonaut.runner_preparation",
                               "--slot", str(directory / "slot.json"), "--projects", str(restored[0]),
                               "--home", str(restored[1]), "--journal", str(restored[2]),
                               "--downloads", str(restored[3]), "--apply-recovery-plan", str(directory / "plan.json"),
                               "--fencing-receipt", str(directory / "fence"),
                               "--storage-receipt", str(directory / "boundary")]
                    missing = subprocess.run(command, capture_output=True, check=False)
                    self.assertNotEqual(missing.returncode, 0)
                    accepted = subprocess.run(command + ["--accept-plan-sha256", plan["plan_sha256"]],
                                              capture_output=True, check=False)
                    self.assertEqual(accepted.returncode, 0, accepted.stderr.decode())
                apply_recovery(self.slot, *restored, **args)
                apply_recovery(self.slot, *restored, **args)
                validate(self.slot, *restored)
                self.assertEqual((restored[2] / "command-receipt").read_bytes(), b"retained command")
                self.assertEqual(Assignment(self.slot, *restored).load(), self.identity)

    def test_paired_recovery_profile_and_virgin_resume_all_boundaries(self):
        for started in (False, True):
            with self.subTest(started=started):
                base = Path(self.temp.name) / f"paired-{started}"
                base.mkdir(mode=0o700)
                roots = [base / name for name in ("projects", "home", "journal", "downloads", "desktop", "dj")]
                for root in roots:
                    root.mkdir(mode=0o700)
                for root in (roots[0], roots[1], roots[3], roots[4]):
                    os.chown(root, 10000, 10000)
                paired = self.slot.model_copy(update={"desktop": PreparedDesktopSlot(
                    url="http://desktop.example", home_id="desktop-home", journal_id="desktop-journal")})
                identity = paired.identity_for(RunnerScope(actor_id="actor", workspace_key="d" * 64)).identity
                body = {"slot": paired.model_dump(), "identity": identity.model_dump(), "reservation_id": "e" * 64}
                prepare(paired, *roots)
                Assignment(paired, *roots[:4]).access(body, create=True)
                Assignment(paired, roots[0], roots[4], roots[5], roots[3], mode="desktop").access(body, create=True)
                if started:
                    profile = roots[4] / ".taskonaut-browser"
                    profile.mkdir(mode=0o700)
                    os.chown(profile, 10000, 10000)
                    (profile / "data").write_bytes(b"browser data")
                    lifecycle = DesktopLifecycle(paired, roots[5], roots[4])
                    profile_receipt = lifecycle._profile_receipt(identity)
                    lifecycle.release()
                    preparation._create(roots[5] / "desktop-profile.json", preparation._encoded(profile_receipt))
                    intent = {key: profile_receipt[key] for key in
                              ("version", "slot_digest", "identity_digest", "preparation_sha256")}
                    preparation._create(roots[5] / "desktop-profile-intent.json", preparation._encoded(intent))
                    record = {"start_id": "retained-start", "identity": identity.model_dump(),
                              "state": "ready", "generation": "a" * 64}
                    start_raw = preparation._encoded(record)
                    preparation._create(roots[5] / "desktop-start.json", start_raw)
                    preparation._create(roots[5] / "desktop-generation.json", preparation._encoded(
                        {"generation": record["generation"]}))
                    preparation._create(roots[5] / "desktop-clean-stop.json", preparation._encoded({
                        "version": 1, "slot_digest": slot_digest(paired), "identity_digest": identity_digest(identity),
                        "generation": record["generation"], "start_sha256": hashlib.sha256(start_raw).hexdigest()}))
                    history = {**record, "start_id": "earlier", "generation": "b" * 64}
                    name = hashlib.sha256(b"earlier").hexdigest()
                    preparation._create(roots[5] / f"desktop-history-{name}.json", preparation._encoded(history))
                for stop in range(1, 14 if started else 13):
                    restored = [base / f"copy-{stop}-{index}" for index in range(6)]
                    for source, target in zip(roots, restored, strict=True):
                        shutil.copytree(source, target)
                    for root in (restored[0], restored[1], restored[3], restored[4]):
                        os.chown(root, 10000, 10000)
                    if started:
                        os.chown(restored[4] / ".taskonaut-browser", 10000, 10000)
                    info = base.stat()
                    storage = json.dumps({"path": str(base), "physical": [info.st_dev, info.st_ino],
                                          "evidence": "accepted boundary"}).encode()
                    fence = b"accepted fence"
                    extra = {"desktop_home": restored[4], "desktop_journal": restored[5]}
                    plan_args = {"recovery_id": "1" * 64, "backup_manifest_sha256": "2" * 64,
                                 "assignment": body, "fencing_receipt": fence,
                                 "fencing_sha256": hashlib.sha256(fence).hexdigest(), "storage_receipt": storage,
                                 "storage_sha256": hashlib.sha256(storage).hexdigest(), **extra}
                    if stop == 1 and not started:
                        intent = restored[5] / "desktop-profile-intent.json"
                        preparation._create(intent, b"unresolved")
                        with self.assertRaises(PermissionError):
                            recovery_plan(paired, *restored[:4], **plan_args)
                        intent.unlink()
                        junk = restored[4] / "unproven"
                        junk.touch()
                        with self.assertRaises(PermissionError):
                            recovery_plan(paired, *restored[:4], **plan_args)
                        junk.unlink()
                    if stop == 1 and started:
                        pending = restored[5] / "desktop-launch.pending"
                        preparation._create(pending, preparation._encoded({"generation": "c" * 64, "start_id": "x"}))
                        with self.assertRaises(PermissionError):
                            recovery_plan(paired, *restored[:4], **plan_args)
                        pending.unlink()
                        generation = restored[5] / "desktop-generation.json"
                        saved_generation = generation.read_bytes()
                        generation.write_bytes(preparation._encoded({"generation": "d" * 64}))
                        with self.assertRaises(PermissionError):
                            recovery_plan(paired, *restored[:4], **plan_args)
                        generation.write_bytes(saved_generation)
                        clean = restored[5] / "desktop-clean-stop.json"
                        saved_clean = clean.read_bytes()
                        clean.write_bytes(b"corrupt")
                        with self.assertRaises(PermissionError):
                            recovery_plan(paired, *restored[:4], **plan_args)
                        clean.write_bytes(saved_clean)
                        history = restored[5] / f"desktop-history-{hashlib.sha256(b'earlier').hexdigest()}.json"
                        saved_history = history.read_bytes()
                        history.write_bytes(b"corrupt")
                        with self.assertRaises(PermissionError):
                            recovery_plan(paired, *restored[:4], **plan_args)
                        history.write_bytes(saved_history)
                    plan = recovery_plan(paired, *restored[:4], **plan_args)
                    lifecycle_before = {name: (restored[5] / name).read_bytes()
                                        for name in plan["desktop_profile"]["lifecycle_sha256"]}
                    args = {"plan": plan, "accept_plan_sha256": plan["plan_sha256"],
                            "fencing_receipt": fence, "storage_receipt": storage, **extra}
                    if stop == 1:
                        with self.assertRaises(PermissionError):
                            apply_recovery(paired, *restored[:4], **{**args, "storage_receipt": b"other boundary"})
                        assignment_file = restored[5] / "assignment.json"
                        assignment_bytes = assignment_file.read_bytes()
                        assignment_file.write_bytes(preparation._encoded({**body, "reservation_id": "f" * 64}))
                        with self.assertRaises(PermissionError):
                            apply_recovery(paired, *restored[:4], **args)
                        assignment_file.write_bytes(assignment_bytes)
                        if started:
                            profile_file = restored[5] / "desktop-profile.json"
                            data = profile_file.read_bytes()
                            profile_file.write_bytes(b"changed")
                            with self.assertRaises(PermissionError):
                                apply_recovery(paired, *restored[:4], **args)
                            profile_file.write_bytes(data)
                            lifecycle_file = restored[5] / "desktop-start.json"
                            lifecycle_data = lifecycle_file.read_bytes()
                            lifecycle_file.write_bytes(b"changed")
                            with self.assertRaises(PermissionError):
                                apply_recovery(paired, *restored[:4], **args)
                            lifecycle_file.write_bytes(lifecycle_data)
                    original = preparation._replace
                    calls = 0

                    def interrupted(path, data, original=original, stop=stop):
                        nonlocal calls
                        original(path, data)
                        calls += 1
                        if calls == stop:
                            raise OSError(errno.ENOSPC, "injected")

                    with patch.object(preparation, "_replace", side_effect=interrupted), self.assertRaises(OSError):
                        apply_recovery(paired, *restored[:4], **args)
                    if stop < (13 if started else 12):
                        with self.assertRaises(PermissionError):
                            validate(paired, *restored[:4])
                        with self.assertRaises(PermissionError):
                            validate(paired, restored[0], restored[4], restored[5], restored[3], mode="desktop")
                        conflict = {**plan, "recovery_id": "3" * 64}
                        conflict["plan_sha256"] = preparation._sha(preparation._encoded(
                            {key: value for key, value in conflict.items() if key != "plan_sha256"}))
                        with self.assertRaises(PermissionError):
                            apply_recovery(paired, *restored[:4], **{**args, "plan": conflict,
                                                                     "accept_plan_sha256": conflict["plan_sha256"]})
                    apply_recovery(paired, *restored[:4], **args)
                    validate(paired, *restored[:4])
                    validate(paired, restored[0], restored[4], restored[5], restored[3], mode="desktop")
                    self.assertEqual(Assignment(paired, *restored[:4]).load(), identity)
                    if started:
                        self.assertEqual((restored[4] / ".taskonaut-browser" / "data").read_bytes(), b"browser data")
                        lifecycle = DesktopLifecycle(paired, restored[5], restored[4])
                        current = lifecycle._profile_receipt(identity)
                        lifecycle.release()
                        self.assertEqual(json.loads((restored[5] / "desktop-profile.json").read_bytes()), current)
                        for name, data in lifecycle_before.items():
                            self.assertEqual((restored[5] / name).read_bytes(), data)
                        if stop == 13:
                            intent = json.loads((restored[5] / "desktop-profile-intent.json").read_bytes())
                            self.assertNotEqual(intent["preparation_sha256"], current["preparation_sha256"])
                            runtime = SlotRuntime(paired, restored[5], restored[0], restored[4], restored[3],
                                                  mode="desktop")
                            fake = SimpleNamespace(stdin=io.BytesIO(), poll=lambda: None)
                            runtime.desktop.launcher = lambda create, fake=fake: fake if not create else None
                            profile_pin = current["profile"]
                            lines = [f"PROFILE {profile_pin[0]} {profile_pin[1]}\n".encode(), b"READY\n"]
                            with patch.object(runtime.desktop, "_line", side_effect=lines):
                                result = runtime.dispatch("/desktop/start", {"identity": identity.model_dump(),
                                                                            "start_id": "after-recovery"})
                            self.assertEqual(result["status"], "ready")
                            self.assertEqual(fake.stdin.getvalue(), b"START\n")
                            runtime.desktop.release()
                    else:
                        self.assertFalse((restored[4] / ".taskonaut-browser").exists())

    def test_unassigned_paired_backup_requires_explicit_plan_and_remains_unassigned(self):
        base = Path(self.temp.name)
        desktop_home, desktop_journal = base / "desktop-original", base / "desktop-journal-original"
        desktop_home.mkdir(mode=0o700)
        desktop_journal.mkdir(mode=0o700)
        os.chown(desktop_home, 10000, 10000)
        paired = self.slot.model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.example", home_id="desktop-home", journal_id="desktop-journal")})
        originals = [*self.paths, desktop_home, desktop_journal]
        prepare(paired, *originals)
        restored = [base / f"unassigned-{index}" for index in range(6)]
        for source, target in zip(originals, restored, strict=True):
            shutil.copytree(source, target)
        for root in (restored[0], restored[1], restored[3], restored[4]):
            os.chown(root, 10000, 10000)
        info = base.stat()
        storage = json.dumps({"path": str(base), "physical": [info.st_dev, info.st_ino],
                              "evidence": "accepted boundary"}).encode()
        fence = b"fenced old source"
        for name, data in (("slot-unassigned.json", paired.model_dump_json().encode()),
                           ("fence-unassigned", fence), ("boundary-unassigned", storage)):
            (base / name).write_bytes(data)
        command = [sys.executable, "-m", "taskonaut.runner_preparation", "--slot", str(base / "slot-unassigned.json"),
                   "--projects", str(restored[0]), "--home", str(restored[1]), "--journal", str(restored[2]),
                   "--downloads", str(restored[3]), "--desktop-home", str(restored[4]),
                   "--desktop-journal", str(restored[5])]
        planning = ["--recovery-plan", "--recovery-id", "1" * 64, "--backup-manifest-sha256", "2" * 64,
                    "--fencing-receipt", str(base / "fence-unassigned"), "--fencing-sha256",
                    hashlib.sha256(fence).hexdigest(), "--storage-receipt", str(base / "boundary-unassigned"),
                    "--storage-sha256", hashlib.sha256(storage).hexdigest()]
        self.assertNotEqual(subprocess.run(command + planning, capture_output=True, check=False).returncode, 0)
        outcome = subprocess.run(command + planning + ["--unassigned"], capture_output=True, check=False)
        self.assertEqual(outcome.returncode, 0, outcome.stderr.decode())
        plan = json.loads(outcome.stdout)
        self.assertIsNone(plan["assignment"])
        args = {"plan": plan, "accept_plan_sha256": plan["plan_sha256"], "fencing_receipt": fence,
                "storage_receipt": storage, "desktop_home": restored[4], "desktop_journal": restored[5]}
        one_sided = restored[5] / "assignment.json"
        preparation._create(one_sided, preparation._encoded(self.body))
        with self.assertRaises(PermissionError):
            apply_recovery(paired, *restored[:4], **args)
        self.assertNotEqual(subprocess.run(command + planning + ["--unassigned"], capture_output=True,
                                           check=False).returncode, 0)
        one_sided.unlink()
        pending = restored[2] / "assignment.pending"
        preparation._create(pending, b"unfinished")
        with self.assertRaises(PermissionError):
            apply_recovery(paired, *restored[:4], **args)
        pending.unlink()
        original = preparation._replace
        calls = 0

        def interrupt(path, data):
            nonlocal calls
            original(path, data)
            calls += 1
            if calls == 4:
                raise OSError(errno.EDQUOT, "injected")

        with patch.object(preparation, "_replace", side_effect=interrupt), self.assertRaises(OSError):
            apply_recovery(paired, *restored[:4], **args)
        with self.assertRaises(PermissionError):
            validate(paired, *restored[:4])
        apply_recovery(paired, *restored[:4], **args)
        self.assertIsNone(Assignment(paired, *restored[:4]).load())
        self.assertIsNone(Assignment(paired, restored[0], restored[4], restored[5], restored[3], mode="desktop").load())

    def test_sequential_paired_restores_preserve_completed_generation(self):
        for assigned in (False, True):
            with self.subTest(assigned=assigned):
                base = Path(self.temp.name) / f"chain-{assigned}"
                base.mkdir(mode=0o700)
                roots = [base / f"original-{index}" for index in range(6)]
                for root in roots:
                    root.mkdir(mode=0o700)
                for root in (roots[0], roots[1], roots[3], roots[4]):
                    os.chown(root, 10000, 10000)
                paired = self.slot.model_copy(update={"desktop": PreparedDesktopSlot(
                    url="http://desktop.example", home_id="desktop-home", journal_id="desktop-journal")})
                identity = paired.identity_for(RunnerScope(actor_id="actor", workspace_key="d" * 64)).identity
                body = {"slot": paired.model_dump(), "identity": identity.model_dump(), "reservation_id": "e" * 64}
                prepare(paired, *roots)
                if assigned:
                    Assignment(paired, *roots[:4]).access(body, create=True)
                    Assignment(paired, roots[0], roots[4], roots[5], roots[3], mode="desktop").access(body, create=True)
                    profile = roots[4] / ".taskonaut-browser"
                    profile.mkdir(mode=0o700)
                    os.chown(profile, 10000, 10000)
                    (profile / "data").write_bytes(b"retained")
                    lifecycle = DesktopLifecycle(paired, roots[5], roots[4])
                    receipt = lifecycle._profile_receipt(identity)
                    lifecycle.release()
                    preparation._create(roots[5] / "desktop-profile.json", preparation._encoded(receipt))
                    intent = {key: receipt[key] for key in
                              ("version", "slot_digest", "identity_digest", "preparation_sha256")}
                    preparation._create(roots[5] / "desktop-profile-intent.json", preparation._encoded(intent))
                info = base.stat()
                storage = json.dumps({"path": str(base), "physical": [info.st_dev, info.st_ino],
                                      "evidence": "accepted boundary"}).encode()
                fence = b"fenced source"
                predecessor_sha = None
                first_state = None
                for number in (1, 2):
                    destination = [base / f"copy-{number}-{index}" for index in range(6)]
                    for source, target in zip(roots, destination, strict=True):
                        shutil.copytree(source, target)
                    for root in (destination[0], destination[1], destination[3], destination[4]):
                        os.chown(root, 10000, 10000)
                    if assigned:
                        os.chown(destination[4] / ".taskonaut-browser", 10000, 10000)
                    extra = {"desktop_home": destination[4], "desktop_journal": destination[5]}
                    kwargs = {"recovery_id": str(number) * 64, "backup_manifest_sha256": "f" * 64,
                              "assignment": body if assigned else None, "fencing_receipt": fence,
                              "fencing_sha256": hashlib.sha256(fence).hexdigest(), "storage_receipt": storage,
                              "storage_sha256": hashlib.sha256(storage).hexdigest(),
                              "predecessor_sha256": predecessor_sha, **extra}
                    if number == 2:
                        with self.assertRaises(PermissionError):
                            recovery_plan(paired, *destination[:4], **{**kwargs, "predecessor_sha256": "0" * 64})
                        state_path = destination[5] / "recovery.json"
                        saved = state_path.read_bytes()
                        state_path.write_bytes(b"corrupt")
                        with self.assertRaises(PermissionError):
                            recovery_plan(paired, *destination[:4], **kwargs)
                        state_path.write_bytes(saved)
                    plan = recovery_plan(paired, *destination[:4], **kwargs)
                    if number == 2:
                        self.assertEqual(plan["predecessor"], first_state)
                        self.assertEqual(plan["predecessor_sha256"], predecessor_sha)
                    apply_args = {"plan": plan, "accept_plan_sha256": plan["plan_sha256"],
                                  "fencing_receipt": fence, "storage_receipt": storage, **extra}
                    if number == 2:
                        original = preparation._replace
                        calls = 0

                        def interrupt(path, data, original=original):
                            nonlocal calls
                            original(path, data)
                            calls += 1
                            if calls == 4:
                                raise OSError(errno.EDQUOT, "injected")

                        with patch.object(preparation, "_replace", side_effect=interrupt), self.assertRaises(OSError):
                            apply_recovery(paired, *destination[:4], **apply_args)
                        with self.assertRaises(PermissionError):
                            validate(paired, *destination[:4])
                        with self.assertRaises(PermissionError):
                            validate(paired, destination[0], destination[4], destination[5], destination[3],
                                     mode="desktop")
                        conflict = {**plan, "recovery_id": "3" * 64}
                        conflict["plan_sha256"] = preparation._sha(preparation._encoded(
                            {key: value for key, value in conflict.items() if key != "plan_sha256"}))
                        with self.assertRaises(PermissionError):
                            apply_recovery(paired, *destination[:4], **{**apply_args, "plan": conflict,
                                                                       "accept_plan_sha256": conflict["plan_sha256"]})
                    apply_recovery(paired, *destination[:4], **apply_args)
                    validate(paired, *destination[:4])
                    validate(paired, destination[0], destination[4], destination[5], destination[3], mode="desktop")
                    self.assertEqual(Assignment(paired, *destination[:4]).load(), identity if assigned else None)
                    state_raw = (destination[2] / "recovery.json").read_bytes()
                    state = json.loads(state_raw)
                    if number == 1:
                        first_state = state
                    else:
                        self.assertEqual(state["predecessor"], first_state)
                    predecessor_sha = hashlib.sha256(state_raw).hexdigest()
                    roots = destination

    def test_interrupted_assignment_fails_closed(self):
        prepare(self.slot, *self.paths)
        (self.paths[2] / "assignment.pending").write_text("partial")
        assignment = Assignment(self.slot, *self.paths)
        with self.assertRaises(PermissionError):
            assignment.load()
        with self.assertRaises(PermissionError):
            assignment.access(self.body, create=True)

    def test_matching_pending_requires_explicit_reconciliation(self):
        prepare(self.slot, *self.paths)
        journal = self.paths[2]
        pending = journal / "assignment.pending"
        pending.write_text(json.dumps(self.body, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n")
        os.chmod(pending, 0o600)
        assignment = Assignment(self.slot, *self.paths)
        with self.assertRaises(PermissionError):
            assignment.access(self.body, create=False)
        with self.assertRaises(PermissionError):
            assignment.access({**self.body, "reservation_id": "f" * 64}, create=True)
        self.assertEqual(assignment.access(self.body, create=True)["status"], "ready")
        self.assertFalse(pending.exists())
        self.assertEqual(assignment.load(), self.identity)

    def test_matching_pending_after_link_is_reconciled(self):
        prepare(self.slot, *self.paths)
        journal = self.paths[2]
        assignment = Assignment(self.slot, *self.paths)
        assignment.access(self.body, create=True)
        os.link(journal / "assignment.json", journal / "assignment.pending")
        with self.assertRaises(PermissionError):
            assignment.access(self.body, create=False)
        self.assertEqual(assignment.access(self.body, create=True)["status"], "ready")
        self.assertFalse((journal / "assignment.pending").exists())

    def test_paired_preparation_validates_each_visible_subset(self):
        desktop_home = Path(self.temp.name) / "desktop-home"
        desktop_journal = Path(self.temp.name) / "desktop-journal"
        desktop_home.mkdir(mode=0o700)
        desktop_journal.mkdir(mode=0o700)
        os.chown(desktop_home, 10000, 10000)
        paired = self.slot.model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.example", home_id="desktop-home", journal_id="desktop-journal")})
        prepare(paired, *self.paths, desktop_home, desktop_journal)
        validate(paired, *self.paths)
        validate(paired, self.paths[0], desktop_home, desktop_journal, self.paths[3], mode="desktop")
        body = {"slot": paired.model_dump(), "identity": paired.identity_for(
            RunnerScope(actor_id="actor", workspace_key="d" * 64)).identity.model_dump(), "reservation_id": "e" * 64}
        desktop = Assignment(paired, self.paths[0], desktop_home, desktop_journal, self.paths[3], mode="desktop")
        self.assertEqual(desktop.access(body, create=True)["mode"], "desktop")
        supervisor = SlotRuntime(paired, desktop_journal, self.paths[0], desktop_home, self.paths[3], mode="desktop")
        self.assertEqual(supervisor.dispatch("/health", {})["mode"], "desktop")
        with self.assertRaises((PermissionError, ValueError)):
            validate(paired, self.paths[0], self.paths[1], desktop_journal, self.paths[3], mode="desktop")

    def test_paired_roots_are_all_checked_before_preparation(self):
        desktop_home = Path(self.temp.name) / "desktop-home"
        desktop_journal = Path(self.temp.name) / "desktop-journal"
        desktop_home.mkdir(mode=0o700)
        desktop_journal.mkdir(mode=0o700)
        os.chown(desktop_home, 10000, 10000)
        paired = self.slot.model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.example", home_id="desktop-home", journal_id="desktop-journal")})
        (desktop_home / "existing").touch()
        with self.assertRaises(ValueError):
            prepare(paired, *self.paths, desktop_home, desktop_journal)
        self.assertFalse((self.paths[2] / "preparation.json").exists())
        with self.assertRaises(ValueError):
            prepare(paired, *self.paths, self.paths[1], desktop_journal)

    def test_competing_claims_are_fenced(self):
        prepare(self.slot, *self.paths)
        barrier = threading.Barrier(2)
        outcomes = []

        def claim(reservation):
            owner = Assignment(self.slot, *self.paths)
            barrier.wait()
            try:
                owner.access({**self.body, "reservation_id": reservation}, create=True)
                outcomes.append("ready")
            except PermissionError:
                outcomes.append("denied")

        workers = [threading.Thread(target=claim, args=(digit * 64,)) for digit in ("1", "2")]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertCountEqual(outcomes, ["ready", "denied"])

    def test_private_roots_require_override_capability(self):
        bounding = int(next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                            if line.startswith("CapBnd:")), 16)
        if not bounding & (1 << 1):
            self.skipTest("CAP_DAC_OVERRIDE is not in the runner capability bounding set")
        prepare(self.slot, *self.paths)
        program = r'''
import ctypes, os, subprocess, sys
from pathlib import Path
from taskonaut.runner_contracts import PreparedRunnerSlot, RunnerScope
from taskonaut.runner_preparation import require_slot_capability, validate
from taskonaut.runner_service import Runtime

class Header(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]
class Data(ctypes.Structure):
    _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32), ("inheritable", ctypes.c_uint32)]
mask = (1 << 5) | (1 << 6) | (1 << 7)
if sys.argv[1] == "with-cap":
    mask |= 1 << 1
header = Header(0x20080522, 0)
data = (Data * 2)()
data[0] = Data(mask, mask, 0)
if ctypes.CDLL(None, use_errno=True).capset(ctypes.byref(header), ctypes.byref(data)) != 0:
    raise OSError(ctypes.get_errno(), "capset")
slot = PreparedRunnerSlot.model_validate_json(sys.argv[2])
projects, home, journal, downloads = [Path(x) for x in sys.argv[3:]]
if sys.argv[1] == "without-cap":
    for action in (require_slot_capability, lambda: validate(slot, projects, home, journal, downloads),
                   lambda: os.open(projects, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)):
        try:
            action()
        except PermissionError:
            continue
        raise AssertionError("private-root guard unexpectedly succeeded")
    print("missing capability refused; marker and cwd access denied")
else:
    require_slot_capability()
    validate(slot, projects, home, journal, downloads)
    identity = slot.identity_for(RunnerScope(actor_id="actor", workspace_key="d" * 64)).identity
    runtime = Runtime(identity, "shell", journal, projects)
    body = {"id": "1" * 32, "identity": identity.model_dump(), "mode": "shell",
            "command": ["/usr/bin/python3", "-c", "import os; from pathlib import Path; "
                        "Path('capability-proof').write_text(str(os.getuid()) + '\\n' + "
                        "next(line for line in Path('/proc/self/status').read_text().splitlines() "
                        "if line.startswith('CapEff:')) )"], "cwd": ".", "stdin": "",
            "timeout": 5, "max_output_bytes": 1024}
    assert runtime.dispatch("/command", body)["state"] == "running"
    process = runtime.processes[body["id"]]
    assert process.wait(timeout=5) == 0
    assert (projects / "capability-proof").stat().st_uid == 10000
    assert (projects / "capability-proof").read_text().splitlines() == ["10000", "CapEff:\t0000000000000000"]
    guest = subprocess.run([sys.executable, "-c", """
import os, sys
for flags in (os.O_RDONLY, os.O_WRONLY):
    try:
        os.open(sys.argv[1], flags)
    except PermissionError:
        continue
    raise AssertionError('guest accessed journal')
""", str(journal / "storage-id")], user=10000, group=10000, extra_groups=(), check=False)
    assert guest.returncode == 0
    print("marker validation and UID10000 pinned command succeeded")
'''
        for mode in ("without-cap", "with-cap"):
            result = subprocess.run([sys.executable, "-c", program, mode, self.slot.model_dump_json(),
                                     *(str(path) for path in self.paths)], text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_nonempty_overlap_symlink_and_reuse_refused(self):
        (self.paths[0] / "data").touch()
        with self.assertRaises(ValueError):
            prepare(self.slot, *self.paths)
        (self.paths[0] / "data").unlink()
        with self.assertRaises(ValueError):
            prepare(self.slot, self.paths[0], self.paths[0], self.paths[2], self.paths[3])
        link = Path(self.temp.name) / "link"
        link.symlink_to(self.paths[0])
        with self.assertRaises(PermissionError):
            prepare(self.slot, link, self.paths[1], self.paths[2], self.paths[3])
        prepare(self.slot, *self.paths)
        for i in range(4):
            fresh = Path(self.temp.name) / f"fresh-{i}"
            fresh.mkdir(mode=0o700)
            if i != 2:
                os.chown(fresh, 10000, 10000)
            paths = self.paths.copy()
            paths[i] = fresh
            with self.assertRaises(ValueError):
                prepare(self.slot, *paths)

    def test_public_guest_roots_refused(self):
        for path in (self.paths[0], self.paths[1], self.paths[3]):
            path.chmod(0o755)
            with self.assertRaises(PermissionError):
                prepare(self.slot, *self.paths)
            path.chmod(0o700)
        prepare(self.slot, *self.paths)
        for path in (self.paths[0], self.paths[1], self.paths[3]):
            path.chmod(0o755)
            with self.assertRaises(PermissionError):
                Assignment(self.slot, *self.paths)
            path.chmod(0o700)

    def test_downloads_must_be_empty_distinct_and_retained(self):
        downloads = self.paths[3]
        (downloads / "data").touch()
        with self.assertRaises(ValueError):
            prepare(self.slot, *self.paths)
        (downloads / "data").unlink()
        with self.assertRaises(ValueError):
            prepare(self.slot, *self.paths[:3], self.paths[0])
        link = Path(self.temp.name) / "downloads-link"
        link.symlink_to(downloads)
        with self.assertRaises(PermissionError):
            prepare(self.slot, *self.paths[:3], link)
        prepare(self.slot, *self.paths)
        replacement = Path(self.temp.name) / "other-downloads"
        replacement.mkdir(mode=0o700)
        os.chown(replacement, 10000, 10000)
        with self.assertRaises(PermissionError):
            Assignment(self.slot, *self.paths[:3], replacement)
        (downloads / ".taskonaut-prepared-slot" / "receipt.json").write_text("damaged")
        with self.assertRaises(PermissionError):
            Assignment(self.slot, *self.paths)

    def test_http_headers_and_old_bound_runtime(self):
        prepare(self.slot, *self.paths)
        runtime = SlotRuntime(self.slot, self.paths[2], self.paths[0], self.paths[1], self.paths[3])
        server = make_server(runtime, Authority(), ("127.0.0.1", 0))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, body, digest, token="valid"):
            connection = http.client.HTTPConnection(*server.server_address)
            connection.request("POST", path, json.dumps(body), {"Authorization": "Bearer " + token,
                               "X-Taskonaut-Runner-Identity": digest})
            response = connection.getresponse()
            raw = response.read()
            data = json.loads(raw) if response.status == 200 else None
            connection.close()
            return response.status, data

        digest = slot_digest(self.slot)
        self.assertEqual(request("/assignment", self.body, digest, "wrong")[0], 401)
        self.assertEqual(request("/command", {}, digest)[0], 401)
        self.assertEqual(request("/assignment/read", self.body, digest)[1]["status"], "unassigned")
        self.assertEqual(request("/assignment", self.body, digest)[1]["status"], "ready")
        self.assertEqual(request("/command", {}, digest)[0], 401)
        self.assertEqual(request("/health", {}, identity_digest(self.identity))[1]["status"], "ready")
        bound = make_server(Runtime(self.identity, "shell", self.paths[2], self.paths[0]), Authority(), ("127.0.0.1", 0))
        threading.Thread(target=bound.serve_forever, daemon=True).start()
        self.addCleanup(bound.server_close)
        self.addCleanup(bound.shutdown)
        connection = http.client.HTTPConnection(*bound.server_address)
        connection.request("POST", "/assignment", json.dumps(self.body), {"Authorization": "Bearer valid", "X-Taskonaut-Runner-Identity": identity_digest(self.identity)})
        self.assertEqual(connection.getresponse().status, 401)
        connection.close()
