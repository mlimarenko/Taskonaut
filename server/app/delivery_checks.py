"""Pass the materialized changes, never the connection, to the offline check pool."""

import asyncio
import hashlib
import json
import re

import httpx

from .connector_errors import ConnectorError


async def tree_digest(request, root, config, sha):
    """Bind the export to the paths, executable bits and Git blobs on the pinned ref."""
    files = {}
    for page in range(1, 102):
        rows, following = await request(
            "GET", root + "/repository/tree", credentials=config,
            params={"ref": sha, "recursive": "true", "per_page": 100, "page": page},
        )
        if not isinstance(rows, list) or len(rows) > 100 or (page > 100 and rows):
            break
        for row in rows:
            if not isinstance(row, dict):
                raise ConnectorError("Invalid GitLab tree entry.", dispatched=False)
            if row.get("type") == "tree" and row.get("mode") == "040000":
                continue
            path, oid = row.get("path"), row.get("id")
            if (row.get("type") != "blob" or row.get("mode") not in ("100644", "100755")
                    or not isinstance(path, str) or not path or path in files
                    or not isinstance(oid, str) or len(oid) != len(sha) or not re.fullmatch("[0-9a-f]+", oid)):
                raise ConnectorError("Unsupported GitLab tree entry. No commit was sent.", dispatched=False)
            files[path] = [row["mode"], oid]
        if not following and len(rows) < 100 and files:
            return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        if following and following != str(page + 1):
            break
        if not rows:
            break
    raise ConnectorError("Could not verify the full GitLab tree. No commit was sent.", dispatched=False)


async def check_delivery(session_id, origin, project_id, sha, archive, actions, tree_sha256):
    if any(item["action"] not in ("create", "update") for item in actions):
        raise ConnectorError("Local checks require text creates or updates. No commit was sent.", dispatched=False)
    changes = [{key: item[key] for key in ("action", "file_path", "content")} for item in actions]
    meta = json.dumps({
        "session_id": session_id, "origin": origin, "project_id": project_id,
        "base_sha": sha, "actions": changes, "tree_sha256": tree_sha256,
    }, ensure_ascii=False).encode()
    transport = httpx.AsyncHTTPTransport(uds="/run/taskonaut-checks/check.sock")
    try:
        async with asyncio.timeout(480), httpx.AsyncClient(transport=transport, timeout=480) as client:
            response = await client.post("http://localhost/check", content=len(meta).to_bytes(4) + meta + archive)
        if response.status_code == 422:
            raise ConnectorError("No local check profile for this project. No commit was sent.", dispatched=False)
        if response.status_code == 429:
            raise ConnectorError("Local check queue full. No commit was sent.", dispatched=False)
        response.raise_for_status()
        job = response.json()
        checks = job["checks"]
        if (job["session_id"] != session_id or job["project_id"] != project_id or job["base_sha"] != sha
                or not isinstance(checks, list) or len(checks) > 16
                or any(not re.fullmatch(r"[\w ().-]{1,64}", item["name"]) for item in checks)):
            raise ValueError
        if job["state"] != "passed" or not checks or any(item["state"] != "passed" for item in checks):
            failed = ", ".join(item["name"] for item in checks if item["state"] == "failed")
            raise ConnectorError(f"Local checks did not pass: {failed or 'incomplete'}. No commit was sent.",
                                 dispatched=False)
        return {
            "base_sha": sha, "archive_sha256": hashlib.sha256(archive).hexdigest(),
            "tree_sha256": tree_sha256, "passed": [item["name"] for item in checks],
        }
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError) as error:
        raise ConnectorError("Local checks unavailable. No commit was sent.", dispatched=False) from error
