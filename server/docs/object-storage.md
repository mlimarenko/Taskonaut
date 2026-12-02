# Private object storage and backups

Taskonaut v1 keeps sessions, messages, permissions, spending records and file metadata in PostgreSQL (`TASKONAUT_DATABASE_URL`, `TASKONAUT_DATABASE_SCHEMA`), and new upload parts, image previews, result ZIPs and browser captures in a private S3-compatible bucket. Complete attachment manifests bind those immutable parts to the original size and hash. The database holds their references. Authenticated Taskonaut URLs, draft ownership, agent scope and media range requests continue to work.

A fresh v1 installation starts from empty database schemas and a private bucket; the installer performs no data or configuration migration. Every role must use the same explicit private destination. Follow [Docker installation](../deploy/docker/README.md) to provision an installation and [the deployment contract](pydantic-deployment.md) for the runtime configuration keys.

## Configure the destination

Provision a private bucket using AWS S3, Cloudflare R2 or a compatible service. Block public access; do not enable public ACLs or automatic object expiration. Configure these values in the deployment's secret store:

```dotenv
OBJECT_STORAGE_BUCKET=<private-bucket>
OBJECT_STORAGE_ENDPOINT=https://<s3-compatible-endpoint>
OBJECT_STORAGE_REGION=us-east-1
OBJECT_STORAGE_PREFIX=<installation-id>/product
TASKONAUT_NATIVE_OBJECT_PREFIX=<installation-id>/native
OBJECT_STORAGE_ACCESS_KEY_ID=<dedicated-key>
OBJECT_STORAGE_SECRET_ACCESS_KEY=<dedicated-secret>
```

`OBJECT_STORAGE_REGION` defaults to `us-east-1`. Leave `OBJECT_STORAGE_ENDPOINT` empty for AWS S3's normal regional endpoint; use the provider's required region for other services, such as `auto` for R2. `OBJECT_STORAGE_SESSION_TOKEN` supports temporary AWS credentials. AWS workload credentials may be used instead of explicit keys. Empty prefixes default to `<installation-id>/product` and `<installation-id>/native`, derived from `TASKONAUT_INSTALLATION_ID` (default `taskonaut`).

The source and native prefixes must be separate and non-overlapping; the installer rejects equal or nested values. The source prefix holds raw SHA-256-addressed objects under `<prefix>/blobs/`; the native prefix holds encrypted objects addressed by `fernet-hmac-sha256-v1` under `<prefix>/`. The app requires object read and write access under both prefixes; it does not require public access or delete permission. All objects use server-generated content-derived keys: SHA-256 for the source prefix and HMAC-SHA-256 for the native prefix. Keep bucket encryption enabled according to your provider's policy.

Object references bind the endpoint, bucket and prefixes. Preserve those values when rotating credentials or restarting the app. The installation persists a scope digest of the database destination and schemas, bucket, endpoint, region, prefixes, Temporal destination and public URL; a changed destination or topology is refused with an explicit migration requirement instead of being applied silently. Changing the destination does not migrate objects. The same configuration and object population must remain available to a restored database. A missing configuration, missing object or failed integrity check returns a storage error; Taskonaut does not silently return an empty file or switch a failed remote write back onto local disk.

## Backup and restore

Keep one recoverable set: a PostgreSQL backup or PITR, the referenced object population, the original `ENCRYPTION_KEY`, `TASKONAUT_NATIVE_ENCRYPTION_KEY` and `SESSION_SECRET`, and the Temporal histories. Use managed PostgreSQL backups or a verified `pg_dump`. The current maintenance requirements and the retained `app.storage_maintenance` scope are in [PostgreSQL runtime data maintenance](postgres-runtime.md#data-maintenance).

Database backups contain conversation history and encrypted application credentials; treat them as private. They are not added to downloadable session artifacts. Preserve the encryption keys and session secret separately in a protected secret store. A database backup is not a backup of the referenced object population. Keep the bucket available and apply any backup retention policy to complete recoverable sets, not to blob age alone: old content can still be referenced by a new database snapshot.

To restore, stop every writer and use an isolated instance with the original private destination configuration. Verify uploaded originals and previews, saved archives, a frozen agent handoff and browser captures from the restored copy before cutover. Taskonaut does not provide automatic production restore, bucket provisioning, retention deletion or scheduled backup.
