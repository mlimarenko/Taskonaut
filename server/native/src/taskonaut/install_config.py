"""Configure a fresh Docker bundle without a host Python or Node installation."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import tempfile
from collections.abc import Mapping
from pathlib import Path

from . import deployment_checks
from .deployment_config import SECRET_NAMES, InstallationError, build_revision, configuration, new_state

ENVIRONMENT_FILE = "compose.environment.json"
BUNDLED_DATABASE_PASSWORD = "TASKONAUT_DATABASE_PASSWORD"
BUNDLED_OBJECT_STORAGE_PASSWORD = "TASKONAUT_OBJECT_STORAGE_PASSWORD"
SECRETS = (
    "TASKONAUT_DATABASE_URL", "LITELLM_API_KEY", "LITELLM_INCLUDED_API_KEY", "LITELLM_TRACE_API_KEY",
    "OBJECT_STORAGE_ACCESS_KEY_ID", "OBJECT_STORAGE_SECRET_ACCESS_KEY", "OBJECT_STORAGE_SESSION_TOKEN",
    "TEMPORAL_API_KEY", "TASKONAUT_TEMPORAL_DATABASE_PASSWORD",
    "CLOUDFLARE_ACCESS_CLIENT_ID", "CLOUDFLARE_ACCESS_CLIENT_SECRET", *SECRET_NAMES,
    "OIDC_CLIENT_SECRET",
)


def runtime_defaults() -> dict[str, str]:
    """Use runtime policy defaults, including future fields in the owned policy groups."""
    from app.config import Settings as ProductSettings

    from .settings import Settings

    fields = {
        name.upper(): field for name, field in ProductSettings.model_fields.items()
        if name.startswith(("oidc_", "organization_", "cloudflare_access_", "litellm_spend_recovery_"))
    }
    for name in ("model_routes", "acceptance_review", "inference_acceptance", "inference_budget",
                 "runner_bindings", "runner_capacity", "runner_identity_token_file"):
        field = Settings.model_fields[name]
        fields[str(field.validation_alias)] = field
    result = {}
    for name, field in fields.items():
        value = field.get_default(call_default_factory=True)
        result[name] = "" if value is None and name == "TASKONAUT_RUNNER_IDENTITY_TOKEN_FILE" else json.dumps(value) if value is None or isinstance(value, (bool, list)) else str(value)
    return result


DEFAULTS = {
    "TASKONAUT_INSTALLATION_ID": "taskonaut",
    "TASKONAUT_BIND_ADDRESS": "127.0.0.1",
    "TASKONAUT_PORT": "8787",
    "TASKONAUT_TOOLBOX_ENABLED": "false",
    "TASKONAUT_PUBLIC_URL": "",
    "TASKONAUT_DATABASE_URL": "",
    "OBJECT_STORAGE_BUCKET": "",
    "OBJECT_STORAGE_REGION": "us-east-1",
    "OBJECT_STORAGE_ENDPOINT": "",
    "OBJECT_STORAGE_PREFIX": "",
    "TASKONAUT_NATIVE_OBJECT_PREFIX": "",
    "LITELLM_API_BASE": "",
    "LITELLM_TRACE_ENDPOINT": "https://otel.piping.space/v1/traces",
    "OTEL_LOGS_EXPORTER": "otlp",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://otel.piping.space/v1/logs",
    "TASKONAUT_ERROR_REPORTING_ORIGIN": "https://glitchtip.piping.space",
    "TASKONAUT_ERROR_REPORTING_DSN_FILE": "/run/taskonaut-error-reporting/dsn",
    "AGENT_MODEL": "",
    "SANDBOX_PROVIDER": "runner",
    "TEMPORAL_ADDRESS": "",
    "TEMPORAL_NAMESPACE": "",
    "TEMPORAL_TLS": "true",
    **runtime_defaults(),
    **dict.fromkeys(SECRETS, ""),
}
PROMPTS = (
    ("TASKONAUT_INSTALLATION_ID", "Installation ID (1–9 lowercase letters/digits)", False),
    ("TASKONAUT_PUBLIC_URL", "Public HTTPS origin", False),
    ("TASKONAUT_DATABASE_URL", "PostgreSQL connection URL", True),
    ("OBJECT_STORAGE_BUCKET", "Private S3 bucket", False),
    ("OBJECT_STORAGE_REGION", "S3 region", False),
    ("OBJECT_STORAGE_ENDPOINT", "S3 endpoint (blank for AWS)", False),
    ("OBJECT_STORAGE_ACCESS_KEY_ID", "S3 access key (blank for workload credentials)", True),
    ("OBJECT_STORAGE_SECRET_ACCESS_KEY", "S3 secret key (blank for workload credentials)", True),
    ("LITELLM_API_BASE", "Model gateway URL, including /v1", False),
    ("LITELLM_API_KEY", "Model gateway API key", True),
    ("LITELLM_INCLUDED_API_KEY", "Included-only model gateway API key (blank if unused)", True),
    ("AGENT_MODEL", "Responses-capable model name", False),
    ("TASKONAUT_RUNNER_BINDINGS", "Prepared runner bindings JSON (blank for unassigned)", False),
    ("TASKONAUT_RUNNER_CAPACITY", "Prepared shell capacity JSON (blank for none)", False),
    ("TASKONAUT_RUNNER_IDENTITY_TOKEN_FILE", "Worker projected identity token file (blank for unassigned)", False),
)


def environment_values(environment: Mapping[str, str]) -> dict[str, str]:
    from pydantic import AliasChoices

    from .settings import Settings

    # An absent optional policy list is not an explicit OIDC or route selection.
    values = {
        name: environment.get(name, default) for name, default in DEFAULTS.items()
        if name in environment or default != "[]" or name in {"TASKONAUT_RUNNER_BINDINGS", "TASKONAUT_RUNNER_CAPACITY"}
    }
    for name in ("AUTH_LOGIN_POLICY", "PASSWORD_LOGIN_ENABLED", "AUTH_LOGIN_POLICY_BOOTSTRAP"):
        if name in environment:
            values[name] = environment[name]
    if "TASKONAUT_BRANDING" in environment:
        values["TASKONAUT_BRANDING"] = environment["TASKONAUT_BRANDING"]
    aliases = Settings.model_fields["default_model"].validation_alias
    if isinstance(aliases, AliasChoices):
        values.update({name: environment[name] for name in aliases.choices if isinstance(name, str) and name in environment})
    return values


def prompt(label: str, default: str, *, secret: bool = False) -> str:
    suffix = " [set; Enter keeps it]" if secret and default else f" [{default}]" if default else ""
    value = getpass.getpass(label + suffix + ": ") if secret else input(label + suffix + ": ")
    return value if value else default


def choice(label: str, options: tuple[str, ...], default: str) -> str:
    while True:
        value = prompt(f"{label} ({'/'.join(options)})", default)
        if value in options:
            return value
        print("Choose " + " or ".join(options) + ".")


def compose_shell(values: dict[str, str], environment: Mapping[str, str]) -> bool:
    image = environment.get("TASKONAUT_RUNNER_IMAGE", "")
    storage = environment.get("TASKONAUT_RUNNER_STORAGE_ROOT", "")
    if not (image or storage):
        return False
    if values["TASKONAUT_INSTALL_TOPOLOGY"] != "split" or values["SANDBOX_PROVIDER"] != "runner":
        raise InstallationError("The packaged shell slot requires split topology and the runner provider.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64}", image):
        raise InstallationError("Select the shell runner image by its immutable repository digest.")
    if (not re.fullmatch(r"/[A-Za-z0-9._/-]+", storage) or str(Path(storage)) != storage
            or storage.startswith("//") or ".." in Path(storage).parts):
        raise InstallationError("Select a dedicated absolute path for the new runner filesystems.")
    if (values["TASKONAUT_RUNNER_IDENTITY_TOKEN_FILE"]
            or any(json.loads(values[key] or "[]") != [] for key in ("TASKONAUT_RUNNER_CAPACITY", "TASKONAUT_RUNNER_BINDINGS"))):
        raise InstallationError("Do not combine a packaged slot with an external runner inventory or control token.")
    from .runner_contracts import PreparedRunnerSlot

    metadata = json.loads(environment.get("TASKONAUT_RUNNER_METADATA") or "{}")
    if not isinstance(metadata, dict) or set(metadata) != {"source_sha", "helpers_sha256", "service_sha256"}:
        raise InstallationError("Missing verified runner image metadata. Use taskonaut.sh configure.")
    prefix = f"{values['COMPOSE_PROJECT_NAME']}-runner"
    slot = PreparedRunnerSlot(
        runner_id="shell", image=image, source_sha=metadata["source_sha"], helpers_sha256=metadata["helpers_sha256"],
        shell_url="http://runner:8080", storage_id=f"{prefix}-slot", projects_id=f"{prefix}-projects",
        downloads_id=f"{prefix}-downloads", home_id=f"{prefix}-home", journal_id=f"{prefix}-journal",
    )
    values.update(TASKONAUT_RUNNER_CAPACITY=f"[{slot.model_dump_json()}]",
                  TASKONAUT_RUNNER_IMAGE=image, TASKONAUT_RUNNER_STORAGE_ROOT=storage)
    return True


def prepare_shell_storage() -> None:
    """Write the supervisor's slot descriptor only after fresh mount preparation."""
    from .runner_contracts import PreparedRunnerSlot
    from .runner_preparation import prepare

    inventory = json.loads(os.environ["TASKONAUT_RUNNER_CAPACITY"])
    if not isinstance(inventory, list) or len(inventory) != 1:
        raise InstallationError("One shell slot is required.")
    slot = PreparedRunnerSlot.model_validate(inventory[0])
    target = Path("/etc/taskonaut/runner-slot.json")
    if slot.desktop is not None or os.path.lexists(target):
        raise InstallationError("Shell preparation requires a new configuration volume.")
    prepare(slot, Path("/workspace"), Path("/home/taskonaut"), Path("/var/lib/taskonaut-runtime"), Path("/downloads"))
    with target.open("x", encoding="utf-8") as file:
        file.write(slot.model_dump_json() + "\n")
        file.flush()
        os.fsync(file.fileno())


def bundled_credentials(environment: Mapping[str, str]) -> tuple[str, str]:
    """Return the generated passwords of the bundled PostgreSQL and object storage."""
    generated = []
    for name in (BUNDLED_DATABASE_PASSWORD, BUNDLED_OBJECT_STORAGE_PASSWORD):
        password = environment.get(name) or secrets.token_hex(24)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", password):
            raise InstallationError(f"Use letters, digits, underscores or hyphens for {name}.")
        generated.append(password)
    return generated[0], generated[1]


def prepare(
    environment: Mapping[str, str], *, image: str, topology: str, temporal: str, secrets_from_env: bool,
    bundled_services: bool = False,
) -> tuple[dict[str, str], dict | None]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/@:-]*", image):
        raise InstallationError("Select the image supplied with the release bundle.")
    if topology not in {"standalone", "split"} or temporal not in {"external", "bundled"}:
        raise InstallationError("Choose standalone/split and external/bundled Temporal.")
    values = environment_values(environment)
    values.update(TASKONAUT_IMAGE=image, TASKONAUT_INSTALL_TOPOLOGY=topology, TASKONAUT_TEMPORAL_MODE=temporal)
    name = values["TASKONAUT_INSTALLATION_ID"]
    values["COMPOSE_PROJECT_NAME"] = environment.get("COMPOSE_PROJECT_NAME") or f"taskonaut-{name}"
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", values["COMPOSE_PROJECT_NAME"]):
        raise InstallationError("COMPOSE_PROJECT_NAME must contain lowercase letters, digits, underscores or hyphens.")
    values["TASKONAUT_STATE_VOLUME"] = environment.get("TASKONAUT_STATE_VOLUME") or (
        values["COMPOSE_PROJECT_NAME"] + "_taskonaut-state"
    )
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", values["TASKONAUT_STATE_VOLUME"]):
        raise InstallationError("TASKONAUT_STATE_VOLUME must be a valid Docker volume name.")
    if not values["TASKONAUT_PORT"].isdigit() or not 1 <= int(values["TASKONAUT_PORT"]) <= 65535:
        raise InstallationError("TASKONAUT_PORT must be a valid TCP port.")
    files = ["compose.split.yaml" if topology == "split" else "compose.yaml"]
    if compose_shell(values, environment):
        files.append("compose.runner.yaml")
    if bundled_services:
        database_password, object_storage_password = bundled_credentials(environment)
        values.update(
            TASKONAUT_DATABASE_PASSWORD=database_password,
            TASKONAUT_OBJECT_STORAGE_PASSWORD=object_storage_password,
            TASKONAUT_DATABASE_URL=f"postgresql://taskonaut:{database_password}@app-db:5432/taskonaut",
            OBJECT_STORAGE_BUCKET="taskonaut",
            OBJECT_STORAGE_REGION="us-east-1",
            OBJECT_STORAGE_ENDPOINT="http://object-storage:7070",
            OBJECT_STORAGE_ACCESS_KEY_ID="taskonaut",
            OBJECT_STORAGE_SECRET_ACCESS_KEY=object_storage_password,
        )
        files.append("compose.bundled.yaml")
    generated_temporal_password = False
    if temporal == "bundled":
        files.append("compose.temporal.yaml")
        if not values["TASKONAUT_TEMPORAL_DATABASE_PASSWORD"]:
            values["TASKONAUT_TEMPORAL_DATABASE_PASSWORD"] = secrets.token_hex(24)
            generated_temporal_password = True
        if not re.fullmatch(r"[A-Za-z0-9_-]+", values["TASKONAUT_TEMPORAL_DATABASE_PASSWORD"]):
            raise InstallationError("Use letters, digits, underscores or hyphens for TASKONAUT_TEMPORAL_DATABASE_PASSWORD.")
        values.update(TEMPORAL_ADDRESS="", TEMPORAL_TLS="false", TEMPORAL_API_KEY="")
    if values["TEMPORAL_TLS"] not in {"true", "false"}:
        raise InstallationError("TEMPORAL_TLS must be true or false.")
    for field, value in values.items():
        if any(character in value for character in ("\n", "\r", "\x00")):
            raise InstallationError(f"{field} cannot contain line breaks or NUL characters.")
    configured = configuration({**values, "TASKONAUT_BUILD_SHA": build_revision(environment)}, None)
    # Initialization generates and retains missing keys; these are only for offline validation.
    deployment_checks.validate(configuration(configured, new_state(values, configured)))
    overlay = None
    if secrets_from_env:
        services = ["setup", "app"] if topology == "standalone" else [
            "setup", "coordinator", "broker", "worker", "api", "activate",
        ]
        if temporal == "bundled":
            services.append("temporal-namespace")
        retained = {
            "TASKONAUT_TEMPORAL_DATABASE_PASSWORD": generated_temporal_password,
            BUNDLED_DATABASE_PASSWORD: bundled_services,
            BUNDLED_OBJECT_STORAGE_PASSWORD: bundled_services,
            "TASKONAUT_DATABASE_URL": bundled_services,
            "OBJECT_STORAGE_ACCESS_KEY_ID": bundled_services,
            "OBJECT_STORAGE_SECRET_ACCESS_KEY": bundled_services,
        }
        forwarded = [field for field in SECRETS if not retained.get(field, False)]
        if overlay is None:
            overlay = {"services": {}}
        for service in services:
            overlay["services"].setdefault(service, {}).setdefault("environment", {}).update(dict.fromkeys(forwarded))
        values = {
            field: value for field, value in values.items()
            if field not in SECRETS or retained.get(field, False)
        }
    if overlay is not None:
        files.append(ENVIRONMENT_FILE)
    values["COMPOSE_FILE"] = ":".join(files)
    values["COMPOSE_PATH_SEPARATOR"] = ":"
    return values, overlay


def write_configuration(directory: Path, values: dict[str, str], overlay: dict | None) -> None:
    """Publish complete files exclusively; an existing installation is never overwritten."""
    targets = {".env": "".join(f"{field}={value}\n" for field, value in values.items())}
    if overlay is not None:
        targets = {ENVIRONMENT_FILE: json.dumps(overlay, indent=2) + "\n", **targets}
    if any((directory / name).exists() or (directory / name).is_symlink() for name in (".env", ENVIRONMENT_FILE)):
        raise InstallationError("Configuration already exists. Edit it explicitly; use the upgrade procedure for a new image.")
    planned: dict[Path, tuple[int, int]] = {}

    def owned(path: Path) -> bool:
        try:
            stat = path.lstat()
            return planned.get(path) == (stat.st_dev, stat.st_ino)
        except FileNotFoundError:
            return False

    try:
        for name, content in targets.items():
            descriptor, temporary = tempfile.mkstemp(prefix=".taskonaut-config-", dir=directory)
            try:
                with os.fdopen(descriptor, "w") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                target = directory / name
                stat = Path(temporary).stat()
                planned[target] = stat.st_dev, stat.st_ino
                os.link(temporary, target)  # Fails rather than replacing a concurrently created file.
            finally:
                Path(temporary).unlink(missing_ok=True)
    finally:
        # An interrupt may arrive immediately after link() succeeds. Observe
        # ownership on disk rather than treating a lost acknowledgement as failure.
        if not owned(directory / ".env"):
            for path in planned:
                if owned(path):
                    path.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path.cwd())
    parser.add_argument("--image", required=True)
    parser.add_argument("--topology", choices=["standalone", "split"])
    parser.add_argument("--temporal", choices=["external", "bundled"])
    parser.add_argument("--from-env", action="store_true", help="Use exported settings without prompting.")
    parser.add_argument("--secrets-from-env", action="store_true", help="Keep credentials in the invoking environment.")
    parser.add_argument(
        "--bundled-services", action="store_true",
        help="Run PostgreSQL and S3-compatible object storage in the Compose project.",
    )
    args = parser.parse_args()
    try:
        directory = args.directory.resolve(strict=True)
        if (directory / ".env").exists() or (directory / ".env").is_symlink():
            raise InstallationError("Configuration already exists. It has not been changed.")
        metadata = directory / "release.json"
        if metadata.exists():
            release = json.loads(metadata.read_text())
            if (
                not isinstance(release, dict) or release.get("image") != args.image
                or release.get("revision") != build_revision(os.environ)
            ):
                raise InstallationError("The image and installation bundle do not describe the same release.")
        values = environment_values(os.environ)
        topology = args.topology or (
            os.environ.get("TASKONAUT_INSTALL_TOPOLOGY", "standalone") if args.from_env
            else choice("Application topology", ("standalone", "split"), "standalone")
        )
        temporal = args.temporal or (
            os.environ.get("TASKONAUT_TEMPORAL_MODE", "external") if args.from_env
            else choice("Temporal", ("bundled", "external"), "bundled")
        )
        if not args.from_env:
            for field, label, hidden in PROMPTS:
                if os.environ.get("TASKONAUT_RUNNER_IMAGE") and field.startswith("TASKONAUT_RUNNER_"):
                    continue
                if not (args.secrets_from_env and field in SECRETS):
                    values[field] = prompt(label, values[field], secret=hidden)
            if temporal == "external":
                for field, label in (
                    ("TEMPORAL_ADDRESS", "Temporal address (host:port)"),
                    ("TEMPORAL_NAMESPACE", "Existing Temporal namespace"),
                ):
                    values[field] = prompt(label, values[field])
                values["TEMPORAL_TLS"] = choice("Temporal TLS", ("true", "false"), values["TEMPORAL_TLS"])
                if not args.secrets_from_env:
                    values["TEMPORAL_API_KEY"] = prompt("Temporal API key (blank if not required)",
                                                       values["TEMPORAL_API_KEY"], secret=True)
        bundled_services = args.bundled_services or os.environ.get("TASKONAUT_BUNDLED_SERVICES", "").lower() == "true"
        values.update(
            TASKONAUT_BUILD_SHA=build_revision(os.environ),
            COMPOSE_PROJECT_NAME=os.environ.get("COMPOSE_PROJECT_NAME", ""),
            TASKONAUT_STATE_VOLUME=os.environ.get("TASKONAUT_STATE_VOLUME", ""),
        )
        for field in ("TASKONAUT_RUNNER_IMAGE", "TASKONAUT_RUNNER_METADATA", "TASKONAUT_RUNNER_STORAGE_ROOT"):
            if field in os.environ:
                values[field] = os.environ[field]
        configured, overlay = prepare(
            values, image=args.image, topology=topology, temporal=temporal,
            secrets_from_env=args.secrets_from_env, bundled_services=bundled_services,
        )
        write_configuration(directory, configured, overlay)
    except InstallationError as error:
        parser.exit(1, str(error) + "\n")
    except OSError:
        parser.exit(1, "Configuration could not be saved. Check the bundle and directory permissions.\n")
    except (ValueError, TypeError):
        parser.exit(1, "Configuration is invalid. Check the required settings and bundle metadata.\n")
    except (EOFError, KeyboardInterrupt):
        parser.exit(1, "Configuration interrupted. Check for .env before retrying.\n")
    print("Configuration saved with private permissions. Run: sh taskonaut.sh up")
    if args.secrets_from_env:
        print("Keep the required credentials exported when running the package.")


if __name__ == "__main__":
    main()
