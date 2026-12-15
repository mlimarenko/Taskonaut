"""Exact named connection instances for native tests.

Every helper takes the instance UUID it works on, so a case that ships two
Slack or GitHub instances cannot silently assert against a sibling. Nothing
here selects "the first row for a provider": a provider name or an unknown
instance is rejected instead of being guessed from the table.

Test-only. The product owns the schema, the routes and the credential writer;
this module only names fixtures and reads them back.
"""

from uuid import UUID

from app.connection_authority import connection_row, revoke_connection, save_if_unchanged
from app.db import now


def known_instance(value, *, what="instance_id"):
    """Return the canonical instance UUID, or refuse anything else."""
    if isinstance(value, str):
        try:
            if str(UUID(value)) == value:
                return value
        except ValueError:
            pass
    raise AssertionError(f"{what} must be a canonical instance UUID, got {value!r}")


def seed_instance(store, provider, instance_id, name, *, label=""):
    """One named draft row with a fixed UUID and no credential yet."""
    instance_id = known_instance(instance_id)
    existing = store.rows("SELECT instance_id FROM connections WHERE instance_id=?", (instance_id,))
    if existing:
        raise AssertionError(f"instance {instance_id} already exists")
    store.execute(
        "INSERT INTO connections(instance_id,provider,name,encrypted,label,updated_at) "
        "VALUES(?,?,?,NULL,?,?)",
        (instance_id, provider, name, label, now()),
    )
    if instance_uuid(store, provider, name) != instance_id:
        raise AssertionError(f"{provider} instance {name!r} was not stored exactly once")
    return instance_id


def instance_uuid(store, provider, name):
    """The UUID of the single row with this provider and name."""
    rows = store.rows(
        "SELECT instance_id FROM connections WHERE provider=? AND name=?", (provider, name),
    )
    if len(rows) != 1:
        raise AssertionError(
            f"expected exactly one {provider} instance named {name!r}, found {len(rows)}",
        )
    return known_instance(rows[0]["instance_id"])


def instance_row(store, instance_id):
    return connection_row(store, known_instance(instance_id))


def revoke(store, instance_id):
    generation = connection_row(store, instance_id)["generation"]
    revoke_connection(store, instance_id, expected_generation=generation)


def connect(store, security, instance_id, credentials, label, *, read_only=None):
    """Persist credentials for one exact instance through the canonical writer."""
    row = instance_row(store, instance_id)
    save_if_unchanged(
        store, security, instance_id, credentials, label, row["encrypted"],
        expected_generation=row["generation"], read_only=read_only,
    )
    return instance_id


async def create_instance(client, provider, name):
    """Create one named draft through the final admin route."""
    response = await client.post(
        "/api/product/connections", json={"provider": provider, "name": name},
    )
    if response.status_code != 200:
        raise AssertionError(response.text)
    created = response.json()
    observed = (created["provider"], created["name"], created["connected"], created["generation"])
    if observed != (provider, name, False, 1):
        raise AssertionError(f"unexpected created instance: {observed}")
    return created


async def enroll(client, instance_id, body):
    """Enroll credentials for exactly this instance; the caller asserts the response."""
    return await client.put(
        f"/api/product/connections/{known_instance(instance_id)}/credentials", json=body,
    )


async def catalog_grants(source, actor_id, instance_id, *, shared_session=False, surface="web"):
    """Every Grant the catalog binds to exactly this instance.

    Grants carry no instance field, so the binding is read from the catalog
    (or from ``_grant_pairs``) and then confirmed through ``resolve_grants``,
    which accepts only exact grant IDs.
    """
    instance_id = known_instance(instance_id)
    if hasattr(source, "catalog"):
        entries = await source.catalog(actor_id, shared_session=shared_session, surface=surface)
    elif hasattr(source, "_grant_pairs"):
        entries = [
            {"id": grant.id, "instance_id": pair_instance}
            for pair_instance, grant in source._grant_pairs(
                actor_id, shared_session=shared_session, surface=surface,
            )
        ]
    else:
        raise AssertionError(
            "catalog_grants needs the ProductConnections service; an HTTP client "
            "returns connection rows, never canonical grants",
        )
    selected = [entry["id"] for entry in entries if entry["instance_id"] == instance_id]
    if len(selected) != len(set(selected)):
        raise AssertionError(f"instance {instance_id} contributes the same grant twice")
    if not selected:
        return []
    return await source.resolve_grants(
        actor_id, selected, shared_session=shared_session, surface=surface,
    )
