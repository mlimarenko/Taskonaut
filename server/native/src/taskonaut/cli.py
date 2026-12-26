"""Local and distributed entrypoints for the Taskonaut application."""

import argparse
from pathlib import Path
lazy import asyncio
lazy import getpass

lazy import uvicorn
lazy from sqlalchemy import select

lazy from .api import create_app
lazy from .models import User
lazy from .security import password_hash
lazy from .worker import make_worker


async def _local_environment(settings, runtime):
    """The local dev server's client owns the correlation interceptor."""
    from pydantic_ai.durable_exec.temporal import PydanticAIPlugin
    from temporalio.testing import WorkflowEnvironment

    from .storage import encrypted_converter
    from .telemetry import CorrelationTracing

    return await WorkflowEnvironment.start_local(
        ip="127.0.0.1",
        namespace=settings.temporal_namespace,
        dev_server_database_filename=str(settings.data_dir.resolve() / "temporal.db"),
        plugins=[PydanticAIPlugin()],
        interceptors=[CorrelationTracing(runtime.database.tracer)],
        data_converter=encrypted_converter(runtime.security, runtime.objects),
    )


async def run(args: argparse.Namespace) -> None:
    from dotenv import load_dotenv

    from .product_config import load_product_config
    from .product_deployment import ProductDeploymentError, require_startable
    from .product_start import _check_listener, _settings
    from .runtime import Runtime
    from .settings import Settings
    from .structured_logging import configure_logging

    configure_logging()
    # Modal's client reads process configuration; Pydantic settings alone does not
    # export values from .env. Existing deployment environment variables win.
    load_dotenv(override=False)
    configured = load_product_config()
    product_config = configured if configured.product_mode == 'existing' else None
    settings = _settings(product_config) if product_config is not None else Settings()
    if args.data_dir and product_config is None:
        settings.data_dir = Path(args.data_dir)
    # Validate canonical configuration in every runtime/account entrypoint, not
    # only existing mode: ignored OIDC settings must fail before native bootstrap.
    if product_config is not None:
        if args.command == "user":
            raise ProductDeploymentError("Existing product identities must be managed through product administration.")
        require_startable(product_config)
        if args.command in {"serve", "worker"}:
            raise ProductDeploymentError("Use python -m taskonaut.product_start serve for the selected product role.")
        if (
            args.command != "dev" or not product_config.local_rehearsal
            or product_config.role != "standalone"
        ):
            raise ProductDeploymentError("Existing-mode dev requires standalone local product rehearsal.")
        _check_listener(product_config, args.host)
    runtime = Runtime(settings, product_config=product_config)
    # Runtime applies the explicit core key, queue and separate native data path.
    settings = runtime.settings
    await runtime.start()
    try:
        if args.command == "user":
            password = getpass.getpass("New user's password: ")
            encoded = await asyncio.to_thread(password_hash, password)
            async with runtime.database.sessions.begin() as db:
                if await db.scalar(select(User.id).where(User.username == args.username)):
                    raise ValueError("That username already exists.")
                db.add(User(
                    username=args.username, display_name=args.name or args.username,
                    password=encoded, role="admin" if args.admin else "member",
                    slack_user_id=args.slack_user,
                ))
            print("User created.")
            return
        if args.command == "eval-process":
            from .process_evals import EvalAssertion, evaluate_historical_run

            raw = args.assertions_json
            if raw.startswith("@"):
                raw = Path(raw[1:]).read_text(encoding="utf-8")
            assertions = EvalAssertion.model_validate_json(raw)
            async with runtime.database.sessions() as db:
                if args.actor_username:
                    actor = await db.scalar(select(User).where(User.username == args.actor_username))
                else:
                    actor = await db.scalar(select(User).where(User.role == "admin").limit(1))
                if actor is None:
                    raise ValueError("Evaluation actor user not found.")
            result = await evaluate_historical_run(
                runtime, actor, args.turn_id, assertions, case_id=args.case_id,
            )
            print(result.model_dump_json(indent=2))
            return
        if args.command == "worker":
            settings.validate_worker()
            await runtime.connect()
            async with make_worker(runtime):
                await asyncio.Event().wait()
            return
        if args.command == "dev":
            settings.validate_worker()
            settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            environment = await _local_environment(settings, runtime)
            async with environment:
                runtime.client = environment.client
                async with make_worker(runtime):
                    await uvicorn.Server(uvicorn.Config(
                        create_app(runtime), host=args.host, port=args.port,
                        log_level="info", access_log=False, log_config=None,
                    )).serve()
            return
        await uvicorn.Server(uvicorn.Config(
            create_app(runtime), host=args.host, port=args.port, log_level="info",
            access_log=False, log_config=None,
        )).serve()
    finally:
        await runtime.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Taskonaut on Pydantic AI Harness")
    parser.add_argument("--data-dir", help="Private application data directory")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "dev"):
        server = commands.add_parser(name)
        server.add_argument("--host", default="127.0.0.1")
        server.add_argument("--port", default=8796, type=int)
    commands.add_parser("worker")
    user = commands.add_parser("user")
    user.add_argument("username")
    user.add_argument("--name")
    user.add_argument("--admin", action="store_true")
    user.add_argument("--slack-user", help="Verified Slack member ID for this user")
    eval_cmd = commands.add_parser("eval-process", help="Evaluate a historical process run offline")
    eval_cmd.add_argument("--turn-id", required=True, help="Turn ID of the historical run")
    eval_cmd.add_argument("--assertions-json", required=True, help="JSON object or @path to assertions JSON")
    eval_cmd.add_argument("--actor-username", help="Username whose visibility scopes the evaluation")
    eval_cmd.add_argument("--case-id", help="Optional evaluation case label")
    args = parser.parse_args()
    from .product_config import ProductConfigurationError
    from .product_deployment import ProductDeploymentError

    try:
        asyncio.run(run(args))
    except (ProductConfigurationError, ProductDeploymentError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
