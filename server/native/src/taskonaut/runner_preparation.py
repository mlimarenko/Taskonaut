"""Explicit preparation and one-time assignment of a virgin shell slot."""
import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from .runner_contracts import PreparedRunnerSlot, RunnerIdentity, identity_digest, slot_digest

MARKER = ".taskonaut-prepared-slot"
PRIVATE_RECEIPT_LIMIT = 1048577


def require_slot_capability() -> None:
    """Require the exact capability set used by the prepared supervisor."""
    status = Path("/proc/thread-self/status").read_text()
    fields = [line.split() for line in status.splitlines() if line.startswith("CapEff:")]
    if len(fields) != 1 or len(fields[0]) != 2:
        raise PermissionError("Cannot establish runner supervisor capabilities")
    try:
        effective = int(fields[0][1], 16)
    except ValueError as exc:
        raise PermissionError("Cannot establish runner supervisor capabilities") from exc
    required = (1 << 1) | (1 << 5) | (1 << 6) | (1 << 7)
    if effective != required:
        raise PermissionError("Prepared slots require exactly DAC_OVERRIDE, KILL, SETGID and SETUID")


def _directory(path: Path, uid: int, private: bool = False) -> os.stat_result:
    if not path.is_absolute() or path != Path(os.path.abspath(path)):
        raise ValueError("Storage paths must be absolute and normalized")
    for part in (path, *path.parents):
        if part.is_symlink():
            raise PermissionError("Symlink in storage path")
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or (private and info.st_mode & 0o077):
        raise PermissionError("Invalid storage ownership or permissions")
    return info


def _private(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise PermissionError("Invalid private receipt")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read(PRIVATE_RECEIPT_LIMIT)
    finally:
        os.close(fd)


def _create(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(fd)
    finally:
        os.close(fd)
    _sync(path.parent)


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=".taskonaut-recovery-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync(path.parent)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def _encoded(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()


def _roots(projects: Path, home: Path, journal: Path, downloads: Path,
           desktop_home: Path | None = None, desktop_journal: Path | None = None) -> dict[str, list[int]]:
    if (desktop_home is None) != (desktop_journal is None):
        raise ValueError("Both desktop roots are required")
    names = ["projects", "home", "journal", "downloads"]
    paths = [projects, home, journal, downloads]
    owners = [10000, 10000, 0, 10000]
    if desktop_home is not None and desktop_journal is not None:
        names.extend(("desktop_home", "desktop_journal"))
        paths.extend((desktop_home, desktop_journal))
        owners.extend((10000, 0))
    infos = [_directory(path, owner, True) for path, owner in zip(paths, owners, strict=True)]
    if [info.st_gid for info in infos] != owners:
        raise PermissionError("Invalid storage group ownership")
    for i, path in enumerate(paths):
        for other in paths[i + 1:]:
            if path == other or path in other.parents or other in path.parents:
                raise ValueError("Overlapping storage roots")
    physical = [[info.st_dev, info.st_ino] for info in infos]
    if len({tuple(item) for item in physical}) != len(paths):
        raise ValueError("Reused physical storage root")
    return dict(zip(names, physical, strict=True))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest(value: str) -> None:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("Expected a SHA-256 digest")


def _completed_chain(state: dict) -> None:
    """Check the linked receipt inventory without discarding earlier generations."""
    fields = {"recovery_id", "plan_sha256", "old_receipt_sha256", "new_receipt_sha256", "status"}
    current = state
    for _ in range(256):
        if (not isinstance(current, dict) or set(current) not in
                (fields, fields | {"predecessor", "predecessor_sha256"}) or current["status"] != "completed"):
            raise ValueError("Invalid completed recovery chain")
        _digest(current["recovery_id"])
        _digest(current["plan_sha256"])
        for name in ("old_receipt_sha256", "new_receipt_sha256"):
            inventory = current[name]
            if not isinstance(inventory, dict) or not inventory:
                raise ValueError("Invalid recovery receipt inventory")
            for key, value in inventory.items():
                if not isinstance(key, str):
                    raise TypeError("Invalid recovery receipt name")
                _digest(value)
        if "predecessor" not in current:
            return
        previous = current["predecessor"]
        _digest(current["predecessor_sha256"])
        if (_sha(_encoded(previous)) != current["predecessor_sha256"] or not isinstance(previous, dict)
                or not isinstance(previous.get("new_receipt_sha256"), dict)
                or any(current["old_receipt_sha256"].get(key) != value
                       for key, value in previous["new_receipt_sha256"].items())):
            raise ValueError("Broken recovery receipt chain")
        current = previous
    raise ValueError("Recovery chain exceeds supported depth")


def _recovery_records(plan: dict, old_hashes: dict, next_bytes: dict[str, bytes],
                      predecessor: dict | None) -> tuple[dict, dict]:
    if any(len(data) > PRIVATE_RECEIPT_LIMIT for data in next_bytes.values()):
        raise ValueError("Recovery component receipt exceeds readable size")
    pending = {"recovery_id": plan["recovery_id"], "plan_sha256": plan["plan_sha256"],
               "old_receipt_sha256": old_hashes,
               "new_receipt_sha256": {name: _sha(data) for name, data in next_bytes.items()},
               "status": "pending"}
    if predecessor is not None:
        pending.update(predecessor=predecessor, predecessor_sha256=plan["predecessor_sha256"])
    completed = {**pending, "status": "completed"}
    _completed_chain(completed)
    if any(len(_encoded(state)) > PRIVATE_RECEIPT_LIMIT for state in (pending, completed)):
        raise ValueError("Recovery journal exceeds readable size")
    return pending, completed


def _predecessor(projects: Path, journal: Path, desktop_journal: Path | None) -> dict | None:
    paths = [journal / "recovery.json"]
    if desktop_journal is not None:
        paths.extend((desktop_journal / "recovery.json", projects / MARKER / "recovery.json"))
    present = [os.path.lexists(path) for path in paths]
    if not any(present):
        return None
    if not all(present):
        raise PermissionError("Incomplete predecessor recovery")
    try:
        raw = _private(paths[0])
        value = json.loads(raw)
        if raw != _encoded(value) or any(_private(path) != raw for path in paths[1:]):
            raise ValueError("Conflicting predecessor recovery")
        _completed_chain(value)
        return value
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise PermissionError("Invalid predecessor recovery") from exc


def _check_profile_intent(path: Path, slot: PreparedRunnerSlot, identity: RunnerIdentity,
                          predecessor: dict | None, old_preparation: bytes) -> None:
    if not os.path.lexists(path):
        return
    accepted = {_sha(old_preparation)}
    while predecessor is not None:
        accepted.add(predecessor["old_receipt_sha256"]["desktop_preparation"])
        accepted.add(predecessor["new_receipt_sha256"]["desktop_preparation"])
        predecessor = predecessor.get("predecessor")
    raw = _private(path)
    intent = json.loads(raw)
    if (not isinstance(intent, dict) or set(intent) != {"version", "slot_digest", "identity_digest", "preparation_sha256"}
            or intent["version"] != 1 or intent["slot_digest"] != slot_digest(slot)
            or intent["identity_digest"] != identity_digest(identity)
            or intent["preparation_sha256"] not in accepted or raw != _encoded(intent)):
        raise ValueError("Unresolved profile intent")


def _lifecycle_hashes(journal: Path) -> dict[str, str]:
    names = sorted(path.name for path in journal.iterdir()
                   if path.name.startswith("desktop-") and path.name != "desktop-profile.json"
                   and path.name.endswith((".json", ".ready", ".pending", ".next")))
    return {name: _sha(_private(journal / name)) for name in names}


def _validate_lifecycle(journal: Path, slot: PreparedRunnerSlot, identity: RunnerIdentity,
                        inventory: dict[str, str]) -> None:
    if any(name.endswith((".pending", ".next", ".ready")) for name in inventory):
        raise ValueError("Unresolved desktop launch")
    start_path = journal / "desktop-start.json"
    generation_path = journal / "desktop-generation.json"
    clean_path = journal / "desktop-clean-stop.json"
    if not os.path.lexists(start_path):
        if os.path.lexists(generation_path) or os.path.lexists(clean_path):
            raise ValueError("Incomplete desktop generation")
        record = None
    else:
        raw = _private(start_path)
        record = json.loads(raw)
        if (not isinstance(record, dict) or set(record) != {"start_id", "identity", "state", "generation"}
                or not isinstance(record["start_id"], str) or not record["start_id"]
                or record["identity"] != identity.model_dump() or record["state"] not in {"starting", "ready"}):
            raise ValueError("Desktop start identity mismatch")
        _digest(record["generation"])
        if _private(generation_path) != _encoded({"generation": record["generation"]}):
            raise ValueError("Desktop generation mismatch")
        if os.path.lexists(clean_path):
            expected = {"version": 1, "slot_digest": slot_digest(slot), "identity_digest": identity_digest(identity),
                        "generation": record["generation"], "start_sha256": _sha(raw)}
            if record["state"] != "ready" or _private(clean_path) != _encoded(expected):
                raise ValueError("Desktop clean-stop mismatch")
    for name in inventory:
        if name.startswith("desktop-history-"):
            history = json.loads(_private(journal / name))
            if (not isinstance(history, dict) or set(history) != {"start_id", "identity", "state", "generation"}
                    or not isinstance(history["start_id"], str) or not history["start_id"]
                    or name != f"desktop-history-{_sha(history['start_id'].encode())}.json"
                    or history["identity"] != identity.model_dump() or history["state"] != "ready"):
                raise ValueError("Invalid desktop history")
            _digest(history["generation"])


def _profile_plan(slot: PreparedRunnerSlot, identity: RunnerIdentity | None, home: Path, journal: Path,
                  old_home: list[int], old_preparation: bytes, new_preparation: bytes,
                  predecessor: dict | None) -> dict:
    profile = home / ".taskonaut-browser"
    receipt_path = journal / "desktop-profile.json"
    intent_path = journal / "desktop-profile-intent.json"
    lifecycle = _lifecycle_hashes(journal)
    if identity is None:
        if (lifecycle or os.path.lexists(profile) or os.path.lexists(receipt_path)
                or set(os.listdir(home)) != {MARKER}):
            raise PermissionError("Unassigned desktop is not virgin")
        return {"old": None, "new": None, "lifecycle_sha256": lifecycle}
    try:
        _validate_lifecycle(journal, slot, identity, lifecycle)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise PermissionError("Invalid desktop lifecycle") from exc
    if not os.path.lexists(profile) and not os.path.lexists(receipt_path):
        if lifecycle or set(os.listdir(home)) != {MARKER}:
            raise PermissionError("Desktop profile initialization is not virgin")
        return {"old": None, "new": None, "lifecycle_sha256": lifecycle}
    if not os.path.lexists(profile) or not os.path.lexists(receipt_path):
        raise PermissionError("Desktop profile lacks provenance")
    info = _directory(profile, 10000, True)
    if info.st_gid != 10000 or info.st_dev != home.stat().st_dev:
        raise PermissionError("Invalid desktop profile group")
    raw = _private(receipt_path)
    try:
        old = json.loads(raw)
        intent = {"version": 1, "slot_digest": slot_digest(slot), "identity_digest": identity_digest(identity),
                  "preparation_sha256": _sha(old_preparation)}
        pin = old["profile"]
        if (set(old) != {*intent, "home", "profile"} or any(old[key] != value for key, value in intent.items())
                or old["home"] != old_home or raw != _encoded(old)
                or not isinstance(pin, list) or len(pin) != 2
                or any(type(value) is not int or value < 0 for value in pin)
                or pin == [info.st_dev, info.st_ino]):
            raise ValueError("Invalid profile provenance")
        _check_profile_intent(intent_path, slot, identity, predecessor, old_preparation)
        new = {**old, "preparation_sha256": _sha(new_preparation),
               "home": list(_roots_profile_home(home)), "profile": [info.st_dev, info.st_ino]}
        return {"old": old, "new": new, "lifecycle_sha256": lifecycle}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise PermissionError("Invalid desktop profile provenance") from exc


def _roots_profile_home(home: Path) -> tuple[int, int]:
    info = _directory(home, 10000, True)
    return info.st_dev, info.st_ino


def _profile_apply(slot: PreparedRunnerSlot, identity: RunnerIdentity | None, home: Path, journal: Path,
                   profile: dict, old_home: list[int], old_preparation: bytes,
                   new_preparation: bytes, predecessor: dict | None) -> tuple[bytes, bytes] | None:
    if (not isinstance(profile, dict) or set(profile) != {"old", "new", "lifecycle_sha256"}
            or _lifecycle_hashes(journal) != profile["lifecycle_sha256"]):
        raise ValueError("Desktop lifecycle receipts changed")
    if identity is not None:
        _validate_lifecycle(journal, slot, identity, profile["lifecycle_sha256"])
    elif profile["old"] is not None or profile["lifecycle_sha256"]:
        raise ValueError("Unassigned desktop is not virgin")
    path = home / ".taskonaut-browser"
    receipt = journal / "desktop-profile.json"
    if profile["old"] is None:
        if (profile["new"] is not None or profile["lifecycle_sha256"] or os.path.lexists(path)
                or os.path.lexists(receipt) or set(os.listdir(home)) != {MARKER}):
            raise ValueError("Desktop profile is not virgin")
        return None
    if identity is None:
        raise ValueError("Unassigned desktop is not virgin")
    info = _directory(path, 10000, True)
    if info.st_gid != 10000 or info.st_dev != home.stat().st_dev:
        raise ValueError("Invalid desktop profile group")
    old = profile["old"]
    intent = {"version": 1, "slot_digest": slot_digest(slot), "identity_digest": identity_digest(identity),
              "preparation_sha256": _sha(old_preparation)}
    if (not isinstance(old, dict) or set(old) != {*intent, "home", "profile"}
            or any(old[key] != value for key, value in intent.items()) or old["home"] != old_home
            or not isinstance(old["profile"], list) or len(old["profile"]) != 2
            or any(type(n) is not int or n < 0 for n in old["profile"])
            or old["profile"] == [info.st_dev, info.st_ino]):
        raise ValueError("Invalid old profile")
    new = {**old, "preparation_sha256": _sha(new_preparation), "home": list(_roots_profile_home(home)),
           "profile": [info.st_dev, info.st_ino]}
    if profile["new"] != new:
        raise ValueError("Profile destination changed")
    intent_path = journal / "desktop-profile-intent.json"
    _check_profile_intent(intent_path, slot, identity, predecessor, old_preparation)
    return _encoded(old), _encoded(new)


def recovery_plan(slot: PreparedRunnerSlot, projects: Path, home: Path, journal: Path,
                  downloads: Path, *, recovery_id: str, backup_manifest_sha256: str,
                  assignment: dict | None, fencing_receipt: bytes, fencing_sha256: str,
                  storage_receipt: bytes, storage_sha256: str,
                  desktop_home: Path | None = None, desktop_journal: Path | None = None,
                  predecessor_sha256: str | None = None) -> dict:
    """Build an offline recovery plan without modifying restored storage.

    The operator must independently verify and accept both opaque receipts. The
    storage receipt is JSON containing the accepted boundary path and its pin.
    """
    paired = getattr(slot, "desktop", None) is not None
    if paired != (desktop_home is not None and desktop_journal is not None):
        raise ValueError("Slot and desktop roots do not match")
    for digest in (recovery_id, backup_manifest_sha256, fencing_sha256, storage_sha256):
        _digest(digest)
    if not fencing_receipt or _sha(fencing_receipt) != fencing_sha256:
        raise PermissionError("Fencing receipt does not match acceptance")
    if not storage_receipt or _sha(storage_receipt) != storage_sha256:
        raise PermissionError("Storage receipt does not match acceptance")
    try:
        boundary = json.loads(storage_receipt)
        if (set(boundary) != {"path", "physical", "evidence"} or not isinstance(boundary["path"], str)
                or not isinstance(boundary["evidence"], str) or not boundary["evidence"].strip()):
            raise ValueError("Invalid boundary receipt")
        boundary_path = Path(boundary["path"])
        info = _directory(boundary_path, 0)
        pin = boundary["physical"]
        if (not isinstance(pin, list) or len(pin) != 2
                or any(type(value) is not int or value < 0 for value in pin)
                or pin != [info.st_dev, info.st_ino]):
            raise ValueError("Boundary identity mismatch")
    except (ValueError, TypeError, KeyError, OSError) as exc:
        raise PermissionError("Invalid bounded-storage receipt") from exc
    paths = {"projects": projects, "home": home, "journal": journal, "downloads": downloads}
    if desktop_home is not None and desktop_journal is not None:
        paths.update(desktop_home=desktop_home, desktop_journal=desktop_journal)
    predecessor = _predecessor(projects, journal, desktop_journal if paired else None)
    if predecessor is None:
        if predecessor_sha256 is not None:
            raise PermissionError("Expected predecessor is absent")
    elif predecessor_sha256 is None or _sha(_encoded(predecessor)) != predecessor_sha256:
        raise PermissionError("Completed predecessor does not match independently accepted hash")
    generation = predecessor
    while generation is not None:
        if generation["recovery_id"] == recovery_id:
            raise PermissionError("Recovery ID already belongs to a completed generation")
        generation = generation.get("predecessor")
    if any(boundary_path not in path.parents for path in paths.values()):
        raise PermissionError("Storage root outside accepted boundary")
    physical = _roots(projects, home, journal, downloads, desktop_home, desktop_journal)
    if any(pin[0] != info.st_dev for pin in physical.values()):
        raise PermissionError("Storage root crosses accepted filesystem boundary")
    raw = _private(journal / "preparation.json")
    try:
        receipt = json.loads(raw)
        pins = receipt["physical"]
        if (set(receipt) != {"slot", "physical"} or receipt["slot"] != slot.model_dump()
                or raw != _encoded(receipt) or set(pins) != set(paths)
                or any(not isinstance(pin, list) or len(pin) != 2
                       or any(type(value) is not int or value < 0 for value in pin) for pin in pins.values())
                or len({tuple(pin) for pin in pins.values()}) != len(pins)
                or any(pins[name] == physical[name] for name in paths)):
            raise ValueError("Invalid restored physical inventory")
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise PermissionError("Restored preparation receipt mismatch") from exc
    if _private(journal / "storage-id") != (slot.storage_id + "\n").encode("ascii"):
        raise PermissionError("Storage identity mismatch")
    hashes = {"preparation": _sha(raw)}
    if paired:
        if (_private(paths["desktop_journal"] / "preparation.json") != raw
                or _private(paths["desktop_journal"] / "storage-id") != (slot.storage_id + "\n").encode("ascii")):
            raise PermissionError("Desktop preparation mismatch")
        hashes["desktop_preparation"] = _sha(raw)
    for name in ("projects", "home", "downloads", *(('desktop_home',) if paired else ())):
        marker = paths[name] / MARKER
        _directory(marker, 0, True)
        marker_raw = _private(marker / "receipt.json")
        if marker_raw != _encoded({"component": name, **receipt}):
            raise PermissionError("Restored marker mismatch")
        hashes[name] = _sha(marker_raw)
    if os.path.lexists(journal / "assignment.pending"):
        raise PermissionError("Incomplete assignment")
    identity = None
    if assignment is None:
        if os.path.lexists(journal / "assignment.json"):
            raise PermissionError("Slot is assigned")
    else:
        if not isinstance(assignment, dict) or set(assignment) != {"slot", "reservation_id", "identity"}:
            raise ValueError("Invalid assignment request")
        identity = RunnerIdentity.model_validate(assignment["identity"])
        _digest(assignment["reservation_id"])
        if (assignment["slot"] != slot.model_dump()
                or slot.identity_for(identity.scope).identity != identity
                or _private(journal / "assignment.json") != _encoded(assignment)):
            raise PermissionError("Restored assignment mismatch")
    profile = None
    if paired:
        if (os.path.lexists(paths["desktop_journal"] / "assignment.pending")
                or (os.path.lexists(paths["desktop_journal"] / "assignment.json") if assignment is None
                    else _private(paths["desktop_journal"] / "assignment.json") != _encoded(assignment))):
            raise PermissionError("Desktop assignment mismatch")
        following = _encoded({"slot": slot.model_dump(), "physical": physical})
        profile = _profile_plan(slot, identity, paths["desktop_home"], paths["desktop_journal"],
                                pins["desktop_home"], raw, following, predecessor)
        if profile["old"] is not None:
            hashes["desktop_profile"] = _sha(_encoded(profile["old"]))
    if predecessor is not None and any(hashes.get(key) != value
                                       for key, value in predecessor["new_receipt_sha256"].items()):
        raise PermissionError("Completed predecessor receipts do not match restored storage")
    plan = {"recovery_id": recovery_id, "backup_manifest_sha256": backup_manifest_sha256,
            "slot": slot.model_dump(), "slot_sha256": _sha(_encoded(slot.model_dump())),
            "source_sha": slot.source_sha, "image": slot.image, "assignment": assignment,
            "old_receipt_sha256": hashes, "old_physical": pins, "new_physical": physical,
            "roots": {name: str(path) for name, path in paths.items()},
            "fencing_receipt_sha256": fencing_sha256, "storage_receipt_sha256": storage_sha256,
            "storage_boundary": boundary}
    if paired:
        plan["desktop_profile"] = profile
    if predecessor is not None:
        plan["predecessor"] = predecessor
        plan["predecessor_sha256"] = _sha(_encoded(predecessor))
    plan = {**plan, "plan_sha256": _sha(_encoded(plan))}
    next_receipt = {"slot": slot.model_dump(), "physical": physical}
    components = ("projects", "home", "downloads", *(("desktop_home",) if paired else ()))
    next_bytes = {"preparation": _encoded(next_receipt), **{
        name: _encoded({"component": name, **next_receipt}) for name in components}}
    if paired:
        next_bytes["desktop_preparation"] = _encoded(next_receipt)
        if profile is None:
            raise ValueError("Missing desktop profile plan")
        if profile["new"] is not None:
            next_bytes["desktop_profile"] = _encoded(profile["new"])
    _recovery_records(plan, hashes, next_bytes, predecessor)
    return plan


def apply_recovery(slot: PreparedRunnerSlot, projects: Path, home: Path, journal: Path,
                   downloads: Path, *, plan: dict, accept_plan_sha256: str,
                   fencing_receipt: bytes, storage_receipt: bytes,
                   desktop_home: Path | None = None, desktop_journal: Path | None = None) -> None:
    """Apply one accepted plan, resuming only its exact recorded generation."""
    if os.geteuid() != 0:
        raise PermissionError("Recovery requires root")
    paired = getattr(slot, "desktop", None) is not None
    if paired != (desktop_home is not None and desktop_journal is not None):
        raise ValueError("Slot and desktop roots do not match")
    _digest(accept_plan_sha256)
    paths = {"projects": projects, "home": home, "journal": journal, "downloads": downloads}
    if desktop_home is not None and desktop_journal is not None:
        paths.update(desktop_home=desktop_home, desktop_journal=desktop_journal)
    lock = os.open(journal, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            fields = {"recovery_id", "backup_manifest_sha256", "slot", "slot_sha256", "source_sha", "image",
                      "assignment", "old_receipt_sha256", "old_physical", "new_physical", "roots",
                      "fencing_receipt_sha256", "storage_receipt_sha256", "storage_boundary", "plan_sha256"}
            if paired:
                fields.add("desktop_profile")
            has_predecessor = isinstance(plan, dict) and "predecessor" in plan
            if has_predecessor:
                fields |= {"predecessor", "predecessor_sha256"}
            if not isinstance(plan, dict) or set(plan) != fields:
                raise ValueError("Invalid plan fields")
            unsigned = {key: value for key, value in plan.items() if key != "plan_sha256"}
            if plan["plan_sha256"] != accept_plan_sha256 or _sha(_encoded(unsigned)) != accept_plan_sha256:
                raise ValueError("Plan acceptance mismatch")
            for value in (plan["recovery_id"], plan["backup_manifest_sha256"], plan["slot_sha256"],
                          plan["fencing_receipt_sha256"], plan["storage_receipt_sha256"]):
                _digest(value)
            predecessor = plan["predecessor"] if has_predecessor else None
            if predecessor is not None:
                _completed_chain(predecessor)
                if _sha(_encoded(predecessor)) != plan["predecessor_sha256"]:
                    raise ValueError("Predecessor hash mismatch")
                generation = predecessor
                while generation is not None:
                    if generation["recovery_id"] == plan["recovery_id"]:
                        raise ValueError("Recovery ID belongs to an earlier generation")
                    generation = generation.get("predecessor")
            elif has_predecessor:
                raise ValueError("Missing predecessor")
            if (plan["slot"] != slot.model_dump() or plan["slot_sha256"] != _sha(_encoded(slot.model_dump()))
                    or plan["source_sha"] != slot.source_sha or plan["image"] != slot.image
                    or plan["roots"] != {name: str(path) for name, path in paths.items()}
                    or not fencing_receipt or _sha(fencing_receipt) != plan["fencing_receipt_sha256"]
                    or not storage_receipt or _sha(storage_receipt) != plan["storage_receipt_sha256"]):
                raise ValueError("Plan inputs changed")
            boundary = json.loads(storage_receipt)
            if (boundary != plan["storage_boundary"] or set(boundary) != {"path", "physical", "evidence"}
                    or not isinstance(boundary["path"], str) or not isinstance(boundary["evidence"], str)
                    or not boundary["evidence"].strip()):
                raise ValueError("Invalid boundary")
            boundary_path = Path(boundary["path"])
            info = _directory(boundary_path, 0)
            pin = boundary["physical"]
            if (not isinstance(pin, list) or len(pin) != 2 or any(type(n) is not int or n < 0 for n in pin)
                    or pin != [info.st_dev, info.st_ino]
                    or any(boundary_path not in path.parents for path in paths.values())):
                raise ValueError("Boundary identity changed")
            physical = _roots(projects, home, journal, downloads, desktop_home, desktop_journal)
            if physical != plan["new_physical"] or any(pin[0] != info.st_dev for pin in physical.values()):
                raise ValueError("Destination identity changed")
            old = plan["old_physical"]
            if (not isinstance(old, dict) or set(old) != set(paths)
                    or any(not isinstance(pin, list) or len(pin) != 2
                           or any(type(n) is not int or n < 0 for n in pin) for pin in old.values())
                    or len({tuple(pin) for pin in old.values()}) != len(old)
                    or any(old[name] == physical[name] for name in paths)):
                raise ValueError("Invalid prior physical inventory")
            assignment = plan["assignment"]
            identity = None
            if assignment is not None:
                if not isinstance(assignment, dict) or set(assignment) != {"slot", "reservation_id", "identity"}:
                    raise ValueError("Invalid assignment")
                _digest(assignment["reservation_id"])
                identity = RunnerIdentity.model_validate(assignment["identity"])
                if (assignment["slot"] != slot.model_dump()
                        or slot.identity_for(identity.scope).identity != identity
                        or _private(journal / "assignment.json") != _encoded(assignment)):
                    raise ValueError("Assignment changed")
            elif os.path.lexists(journal / "assignment.json"):
                raise ValueError("Unassigned slot is now assigned")
            if (os.path.lexists(journal / "assignment.pending")
                    or _private(journal / "storage-id") != (slot.storage_id + "\n").encode("ascii")):
                raise ValueError("Assignment or storage identity changed")
            if paired and (os.path.lexists(paths["desktop_journal"] / "assignment.pending")
                           or (os.path.lexists(paths["desktop_journal"] / "assignment.json") if assignment is None
                               else _private(paths["desktop_journal"] / "assignment.json") != _encoded(assignment))
                           or _private(paths["desktop_journal"] / "storage-id") != (slot.storage_id + "\n").encode("ascii")):
                raise ValueError("Desktop assignment or storage identity changed")
            prior = {"slot": slot.model_dump(), "physical": old}
            following = {"slot": slot.model_dump(), "physical": physical}
            targets = {"preparation": journal / "preparation.json"}
            if paired:
                targets["desktop_preparation"] = paths["desktop_journal"] / "preparation.json"
            components = ("projects", "home", "downloads", *(("desktop_home",) if paired else ()))
            for name in components:
                marker = paths[name] / MARKER
                _directory(marker, 0, True)
                targets[name] = marker / "receipt.json"
            previous = {"preparation": _encoded(prior), **{
                name: _encoded({"component": name, **prior}) for name in components}}
            next_bytes = {"preparation": _encoded(following), **{
                name: _encoded({"component": name, **following}) for name in components}}
            if paired:
                previous["desktop_preparation"] = _encoded(prior)
                next_bytes["desktop_preparation"] = _encoded(following)
                profile_bytes = _profile_apply(slot, identity, paths["desktop_home"], paths["desktop_journal"],
                                               plan["desktop_profile"], old["desktop_home"],
                                               _encoded(prior), _encoded(following), predecessor)
                if profile_bytes is not None:
                    targets["desktop_profile"] = paths["desktop_journal"] / "desktop-profile.json"
                    previous["desktop_profile"], next_bytes["desktop_profile"] = profile_bytes
            old_hashes = {name: _sha(data) for name, data in previous.items()}
            if plan["old_receipt_sha256"] != old_hashes:
                raise ValueError("Prior receipt hashes changed")
            if predecessor is not None and any(old_hashes.get(key) != value
                                               for key, value in predecessor["new_receipt_sha256"].items()):
                raise ValueError("Predecessor receipt inventory mismatch")
            pending, completed = _recovery_records(plan, old_hashes, next_bytes, predecessor)
            state_paths = [journal / "recovery.json"]
            if paired:
                state_paths.append(paths["desktop_journal"] / "recovery.json")
            barrier = projects / MARKER / "recovery.json"
            all_state_paths = ([barrier] if paired else []) + state_paths
            states = []
            for state_path in all_state_paths:
                if os.path.lexists(state_path):
                    raw = _private(state_path)
                    state = json.loads(raw)
                    if state not in (predecessor, pending, completed) or raw != _encoded(state):
                        raise ValueError("Conflicting recovery generation")
                    states.append(state)
                else:
                    if predecessor is not None:
                        raise ValueError("Missing predecessor generation")
                    states.append(None)
            actual = {name: _private(path) for name, path in targets.items()}
            if any(data not in (previous[name], next_bytes[name]) for name, data in actual.items()):
                raise ValueError("Conflicting component receipt")
            if all(state == predecessor for state in states) and actual != previous:
                raise ValueError("Unowned next-generation receipt")
            if paired and states[0] == predecessor and any(state != predecessor for state in states[1:]):
                raise ValueError("Missing paired recovery barrier")
            if paired and any(state == predecessor for state in states[1:]) and actual != previous:
                raise ValueError("Recovery journals were not both established")
            if any(state == completed for state in states) and actual != next_bytes:
                raise ValueError("Completed generation is inconsistent")
            if paired and states[0] == completed and any(state != completed for state in states[1:]):
                raise ValueError("Incomplete paired recovery")
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise PermissionError("Recovery plan or restored state mismatch") from exc
        if all(state == completed for state in states):
            return
        for state_path, state in zip(all_state_paths, states, strict=True):
            if state == predecessor:
                _replace(state_path, _encoded(pending))
        for name, path in targets.items():
            if actual[name] == previous[name]:
                _replace(path, next_bytes[name])
        for state_path in state_paths:
            _replace(state_path, _encoded(completed))
        if paired:
            _replace(barrier, _encoded(completed))
    finally:
        os.close(lock)


def prepare(slot: PreparedRunnerSlot, projects: Path, home: Path, journal: Path, downloads: Path,
            desktop_home: Path | None = None, desktop_journal: Path | None = None) -> None:
    """Initialize the complete explicitly selected, empty storage inventory."""
    if os.geteuid() != 0:
        raise PermissionError("Preparation requires root")
    paired = getattr(slot, "desktop", None) is not None
    if paired != (desktop_home is not None and desktop_journal is not None):
        raise ValueError("Slot and desktop roots do not match")
    physical = _roots(projects, home, journal, downloads, desktop_home, desktop_journal)
    paths = [projects, home, journal, downloads]
    if desktop_home is not None and desktop_journal is not None:
        paths.extend((desktop_home, desktop_journal))
    if any(any(path.iterdir()) for path in paths):
        raise ValueError("Storage roots must be empty")
    receipt = {"slot": slot.model_dump(), "physical": physical}
    markers = [("projects", projects), ("home", home), ("downloads", downloads)]
    if desktop_home is not None:
        markers.append(("desktop_home", desktop_home))
    for name, path in markers:
        marker = path / MARKER
        marker.mkdir(mode=0o700)
        _create(marker / "receipt.json", _encoded({"component": name, **receipt}))
        _sync(path)
    _create(journal / "storage-id", (slot.storage_id + "\n").encode("ascii"))
    _create(journal / "preparation.json", _encoded(receipt))
    if desktop_journal is not None:
        _create(desktop_journal / "storage-id", (slot.storage_id + "\n").encode("ascii"))
        _create(desktop_journal / "preparation.json", _encoded(receipt))


def _remove_entry(dir_fd: int, name: str) -> None:
    """Delete a file, symlink, socket or directory tree without following symlinks."""
    info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if stat.S_ISDIR(info.st_mode):
        child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            for child in list(os.listdir(child_fd)):
                _remove_entry(child_fd, child)
        finally:
            os.close(child_fd)
        os.rmdir(name, dir_fd=dir_fd)
    else:
        os.unlink(name, dir_fd=dir_fd)


def _wipe_root_preserving_marker(root: Path) -> None:
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(root_fd)
        if not stat.S_ISDIR(info.st_mode):
            raise PermissionError("Storage root is not a directory")
        for name in list(os.listdir(root_fd)):
            if name == MARKER:
                continue
            _remove_entry(root_fd, name)
        os.fsync(root_fd)
    finally:
        os.close(root_fd)


def _clean_runtime_tmp(tmp_root: Path) -> None:
    try:
        tmp_fd = os.open(tmp_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    try:
        for name in ("taskonaut-xdg", "taskonaut-dbus", ".X99-lock", "taskonaut-native-desktop"):
            try:
                _remove_entry(tmp_fd, name)
            except FileNotFoundError:
                continue
        try:
            x11_fd = os.open(".X11-unix", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=tmp_fd)
        except FileNotFoundError:
            return
        try:
            try:
                _remove_entry(x11_fd, "X99")
            except FileNotFoundError:
                pass
        finally:
            os.close(x11_fd)
    finally:
        os.close(tmp_fd)


def validate(slot: PreparedRunnerSlot, projects: Path, home: Path, journal: Path, downloads: Path,
             *, mode: str = "shell") -> None:
    recovery = journal / "recovery.json"
    barrier = projects / MARKER / "recovery.json"
    recovery_raw = None
    state = None
    if os.path.lexists(recovery):
        try:
            recovery_raw = _private(recovery)
            state = json.loads(recovery_raw)
            if recovery_raw != _encoded(state):
                raise ValueError("Incomplete recovery")
            _completed_chain(state)
        except (ValueError, TypeError, AttributeError) as exc:
            raise PermissionError("Incomplete or invalid recovery") from exc
    barrier_raw = _private(barrier) if os.path.lexists(barrier) else None
    if getattr(slot, "desktop", None) is not None and barrier_raw != recovery_raw:
        raise PermissionError("Incomplete paired recovery")
    is_unified = bool(getattr(slot, "unified", False))
    if mode not in {"shell", "desktop", "unified"}:
        raise ValueError("Slot does not support mode")
    if mode == "unified" and not is_unified:
        raise ValueError("Slot does not support mode")
    if mode == "desktop" and getattr(slot, "desktop", None) is None and not is_unified:
        raise ValueError("Slot does not support mode")
    desktop_layout = mode == "desktop" and not is_unified
    physical = _roots(projects, home, journal, downloads)
    if desktop_layout:
        physical["desktop_home"] = physical.pop("home")
        physical["desktop_journal"] = physical.pop("journal")
    raw = _private(journal / "preparation.json")
    try:
        receipt = json.loads(raw)
        pins = receipt["physical"]
        names = {"projects", "home", "journal", "downloads"}
        if getattr(slot, "desktop", None) is not None:
            names |= {"desktop_home", "desktop_journal"}
        if (set(receipt) != {"slot", "physical"} or receipt["slot"] != slot.model_dump()
                or set(pins) != names or raw != _encoded(receipt)
                or any(not isinstance(pin, list) or len(pin) != 2
                       or any(type(value) is not int or value < 0 for value in pin) for pin in pins.values())
                or len({tuple(pin) for pin in pins.values()}) != len(pins)
                or any(pins[name] != pin for name, pin in physical.items())):
            raise ValueError("Invalid physical inventory")
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise PermissionError("Preparation receipt mismatch") from exc
    if raw != _encoded(receipt):
        raise PermissionError("Preparation receipt mismatch")
    if _private(journal / "storage-id") != (slot.storage_id + "\n").encode("ascii"):
        raise PermissionError("Storage identity mismatch")
    home_name = "desktop_home" if desktop_layout else "home"
    for name, path in (("projects", projects), (home_name, home), ("downloads", downloads)):
        marker = path / MARKER
        _directory(marker, 0, True)
        if _private(marker / "receipt.json") != _encoded({"component": name, **receipt}):
            raise PermissionError("Storage marker mismatch")
    if recovery_raw is not None:
        if state is None:
            raise PermissionError("Incomplete or invalid recovery")
        prep_name = "desktop_preparation" if desktop_layout else "preparation"
        expected = {prep_name: _sha(raw), **{
            name: _sha(_encoded({"component": name, **receipt}))
            for name in ("projects", home_name, "downloads")}}
        if desktop_layout:
            profile_path = journal / "desktop-profile.json"
            if "desktop_profile" in state["new_receipt_sha256"]:
                expected["desktop_profile"] = _sha(_private(profile_path))
        if (any(state["new_receipt_sha256"].get(key) != value for key, value in expected.items())
                or _private(recovery) != recovery_raw
                or (barrier_raw is not None and _private(barrier) != barrier_raw)):
            raise PermissionError("Recovery completion mismatch")
    elif os.path.lexists(recovery):
        raise PermissionError("Recovery began during validation")
    elif getattr(slot, "desktop", None) is not None and os.path.lexists(barrier):
        raise PermissionError("Paired recovery began during validation")


class Assignment:
    def __init__(self, slot: PreparedRunnerSlot, projects: Path, home: Path, journal: Path, downloads: Path,
                 *, mode: str = "shell"):
        self.slot, self.projects, self.home, self.journal, self.downloads = slot, projects, home, journal, downloads
        self.mode = mode
        validate(slot, projects, home, journal, downloads, mode=mode)

    def access(self, body: dict, *, create: bool) -> dict:
        if set(body) != {"slot", "reservation_id", "identity"}:
            raise ValueError("Invalid assignment request")
        slot = PreparedRunnerSlot.model_validate(body["slot"])
        identity = RunnerIdentity.model_validate(body["identity"])
        reservation = body["reservation_id"]
        if (slot != self.slot or not isinstance(reservation, str)
                or not re.fullmatch(r"[0-9a-f]{64}", reservation)
                or slot.identity_for(identity.scope).identity != identity):
            raise PermissionError("Assignment does not match prepared slot")
        expected = _encoded(body)
        validate(self.slot, self.projects, self.home, self.journal, self.downloads, mode=self.mode)
        lock = os.open(self.journal / "assignment.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                raise PermissionError("Invalid assignment lock")
            fcntl.flock(lock, fcntl.LOCK_EX)
            validate(self.slot, self.projects, self.home, self.journal, self.downloads, mode=self.mode)
            path = self.journal / "assignment.json"
            pending = self.journal / "assignment.pending"
            if os.path.lexists(pending):
                if not create or _private(pending) != expected:
                    raise PermissionError("Incomplete or conflicting assignment")
                try:
                    actual = _private(path)
                except FileNotFoundError:
                    os.link(pending, path, follow_symlinks=False)
                    _sync(self.journal)
                else:
                    if actual != expected:
                        raise PermissionError("Slot already assigned")
                pending.unlink()
                _sync(self.journal)
            try:
                actual = _private(path)
            except FileNotFoundError:
                if not create:
                    return {"status": "unassigned", "mode": self.mode, "protocol": 2}
                _create(pending, expected)
                os.link(pending, path, follow_symlinks=False)
                _sync(self.journal)
                pending.unlink()
                _sync(self.journal)
                actual = expected
            if actual != expected:
                raise PermissionError("Slot already assigned")
            return {**identity.model_dump(), "mode": self.mode, "status": "ready", "protocol": 2}
        finally:
            os.close(lock)

    def load(self) -> RunnerIdentity | None:
        validate(self.slot, self.projects, self.home, self.journal, self.downloads, mode=self.mode)
        try:
            data = json.loads(_private(self.journal / "assignment.json"))
        except FileNotFoundError:
            if os.path.lexists(self.journal / "assignment.pending"):
                raise PermissionError("Incomplete assignment")
            return None
        result = self.access(data, create=False)
        if result["status"] != "ready":
            raise ValueError("Invalid retained assignment")
        return RunnerIdentity.model_validate(data["identity"])

    def reset(self, *, tmp_root: Path = Path("/tmp")) -> dict:
        """Inode-preserving reset back to an unassigned, virgin prepared slot."""
        lock = os.open(self.journal / "assignment.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
                raise PermissionError("Invalid assignment lock")
            fcntl.flock(lock, fcntl.LOCK_EX)
            for root in (self.projects, self.home, self.downloads):
                _wipe_root_preserving_marker(root)
            _clean_runtime_tmp(tmp_root)
            journal_fd = os.open(self.journal, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                removable_dirs = ("commands", "shell-commands", "desktop-commands")
                removable_files = {
                    "desktop-start.json",
                    "desktop-generation.json",
                    "desktop-clean-stop.json",
                    "desktop-profile.json",
                    "desktop-profile-intent.json",
                    "desktop-launch.pending",
                    "desktop-start.next",
                    "desktop-start.ready",
                    "desktop-generation.next",
                    "assignment.pending",
                }
                for name in list(os.listdir(journal_fd)):
                    if (
                        name in removable_dirs
                        or name in removable_files
                        or (name.startswith("desktop-history-") and name.endswith(".json"))
                    ):
                        try:
                            _remove_entry(journal_fd, name)
                        except FileNotFoundError:
                            continue
                try:
                    os.unlink("assignment.json", dir_fd=journal_fd)
                except FileNotFoundError:
                    pass
                os.fsync(journal_fd)
            finally:
                os.close(journal_fd)
            validate(self.slot, self.projects, self.home, self.journal, self.downloads, mode=self.mode)
            return {"status": "unassigned", "mode": self.mode, "protocol": 2}
        finally:
            os.close(lock)


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare explicitly empty shell slot storage")
    parser.add_argument("--slot", type=Path, required=True)
    parser.add_argument("--projects", type=Path, required=True)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--downloads", type=Path, required=True)
    parser.add_argument("--desktop-home", type=Path)
    parser.add_argument("--desktop-journal", type=Path)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--recovery-plan", action="store_true")
    operation.add_argument("--apply-recovery-plan", type=Path)
    parser.add_argument("--accept-plan-sha256")
    parser.add_argument("--recovery-id")
    parser.add_argument("--backup-manifest-sha256")
    parser.add_argument("--predecessor-sha256")
    assignment_mode = parser.add_mutually_exclusive_group()
    assignment_mode.add_argument("--assignment", type=Path)
    assignment_mode.add_argument("--unassigned", action="store_true")
    parser.add_argument("--fencing-receipt", type=Path)
    parser.add_argument("--fencing-sha256")
    parser.add_argument("--storage-receipt", type=Path)
    parser.add_argument("--storage-sha256")
    args = parser.parse_args()
    slot = PreparedRunnerSlot.model_validate_json(args.slot.read_bytes())
    inputs = (args.recovery_id, args.backup_manifest_sha256, args.fencing_receipt,
              args.fencing_sha256, args.storage_receipt, args.storage_sha256)
    if args.recovery_plan:
        if (any(value is None for value in inputs) or args.accept_plan_sha256 is not None
                or (args.assignment is None and not args.unassigned)):
            parser.error("Recovery planning requires all acceptance inputs")
        if args.unassigned:
            assignment = None
        elif args.assignment is not None:
            assignment = json.loads(args.assignment.read_bytes())
        else:
            parser.error("Recovery planning requires an assignment mode")
        if not args.unassigned and not isinstance(assignment, dict):
            parser.error("Assignment must be an object; use --unassigned for an unassigned slot")
        plan = recovery_plan(slot, args.projects, args.home, args.journal, args.downloads,
                             recovery_id=args.recovery_id, backup_manifest_sha256=args.backup_manifest_sha256,
                             assignment=assignment,
                             fencing_receipt=args.fencing_receipt.read_bytes(), fencing_sha256=args.fencing_sha256,
                             storage_receipt=args.storage_receipt.read_bytes(), storage_sha256=args.storage_sha256,
                             desktop_home=args.desktop_home, desktop_journal=args.desktop_journal,
                             predecessor_sha256=args.predecessor_sha256)
        print(_encoded(plan).decode(), end="")
    elif args.apply_recovery_plan is not None:
        if (not args.accept_plan_sha256 or args.fencing_receipt is None or args.storage_receipt is None
                or args.unassigned or args.predecessor_sha256 is not None
                or any(value is not None for value in (args.recovery_id, args.backup_manifest_sha256,
                                                       args.assignment, args.fencing_sha256, args.storage_sha256))):
            parser.error("Recovery apply requires the accepted plan and exact receipt files")
        apply_recovery(slot, args.projects, args.home, args.journal, args.downloads,
                       plan=json.loads(args.apply_recovery_plan.read_bytes()),
                       accept_plan_sha256=args.accept_plan_sha256,
                       fencing_receipt=args.fencing_receipt.read_bytes(),
                       storage_receipt=args.storage_receipt.read_bytes(),
                       desktop_home=args.desktop_home, desktop_journal=args.desktop_journal)
    else:
        if (any(value is not None for value in inputs) or args.accept_plan_sha256 is not None
                or args.assignment is not None or args.unassigned or args.predecessor_sha256 is not None):
            parser.error("Recovery inputs require --recovery-plan")
        prepare(slot, args.projects, args.home, args.journal, args.downloads, args.desktop_home, args.desktop_journal)


if __name__ == "__main__":
    main()
