# Product contracts

- UI in `native/web` or `frontend`: follow the [UI skill](.agents/skills/taskonaut-ui/SKILL.md) and [shared shadcn contract](docs/shadcn-ui.md). Verify changed pages in the browser.
- FastAPI routes, payloads and `/api` callers: follow the [typesafety skill](.agents/skills/e2e-typesafety/SKILL.md). Generate TypeScript from Pydantic → OpenAPI → hey-api; no handwritten payload types.
- Schema: follow the [current baseline procedure](docs/schema-migrations.md). Change the owning metadata and manifest together; no historical migration runner, conversion or reset on startup. Use isolated PostgreSQL to verify empty initialization, constraints, indexes, reads/writes and rejection of altered or unreceipted schemas. Financial carry requires exact ledger/grant preservation and crash/retry qualification before activation.
