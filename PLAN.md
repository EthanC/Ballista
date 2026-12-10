# Ballista: framework foundation

## Context

The repo held Moniker (a run-once username availability checker). Its files are deleted in the working tree; only `README.md` (stub), `.gitignore`, `LICENSE` and `.github/FUNDING.yaml` remain, and the remote already points at `EthanC/Ballista`. Ballista replaces it: check username availability across services, report via Discord webhook, and claim names where a service supports it.

This plan builds only the framework. No real service modules are written. Moniker's code (git HEAD) is reference for logging habits and README shape; nothing is reused directly.

## Decisions (confirmed with user)

- Idiomatic modern Python, `src/ballista/` package, run as `uv run ballista` / `python -m ballista`.
- Async: asyncio + Niquests `AsyncSession`.
- Environment variables for app-wide config (pydantic-settings, `.env` supported); `config.toml` for service-level config (pydantic models).
- Several instances per service, each independent (own usernames, webhooks, claim flag, delay).
- `usernames` is ordered by claim priority; after a claim, lower-priority names are dropped and higher-priority names can still replace it ("upgrade").
- `delay` = seconds between each username query within an instance.
- Two run modes: never-ending (every instance cycles forever, independently) or run-once (all instances make one pass concurrently, then exit).
- Service rate limits are enforced by core and override configured delays.
- `AGENTS.md` is part of the deliverable.

## Stack (versions verified 2026-12-09)

| Package | Version | Notes |
|---|---|---|
| Python | 3.15 (`requires-python = ">=3.15"`) | `.python-version` = 3.15; always the latest release |
| niquests | 3.21.3 | musllinux wheels exist for its native deps (`qh3`, `jh2`); no build tools on Alpine |
| loguru | 0.8.0 | |
| loguru-discord | 2.2.0 | `AsyncDiscordSink`, `Intercept.setup()` |
| discord-clyde | 1.2.0 | `Webhook.execute_async()`, Components v2 |
| pydantic, pydantic-settings | latest | |
| dev: ruff, ty, pytest, pytest-asyncio | latest | `[dependency-groups] dev` |

Build backend `uv_build`; console script `ballista = "ballista.__main__:main"`; ruff `select = ["I"]` plus formatter, as in Moniker. Type checking with ty (`uv run ty check`), configured under `[tool.ty]` in `pyproject.toml` to cover `src` and `tests`; the codebase must pass with no ignores beyond what a third-party stub gap forces (each one commented).

## Layout

```
pyproject.toml, uv.lock, .python-version
Dockerfile, .dockerignore, compose.yaml
.env.example, config.example.toml, README.md, AGENTS.md
.gitignore                       (append config.toml)
.github/workflows/ci.yaml
src/ballista/
  __init__.py        __version__
  __main__.py        main(): asyncio.run(Ballista().run())
  app.py             Ballista orchestrator
  settings.py        env settings
  config.py          config.toml loading, InstanceConfig, ConfigError
  log.py             Loguru setup, Discord sink, stdlib intercept
  http.py            AsyncSession factory
  notifier.py        Clyde notifications
  models.py          Availability, ClaimResult
  ratelimit.py       RateLimiter, RateLimited
  runner.py          InstanceRunner
  services/
    __init__.py      registry + discovery
    base.py          Service ABC
tests/               conftest.py (FakeService), test_config, test_registry,
                     test_ratelimit, test_runner, test_notifier
```

## Configuration

Environment (`settings.py`, `BaseSettings` with `env_file=".env"`):

| Variable | Default | Purpose |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Console log level |
| `LOG_DISCORD_WEBHOOK_URL` | unset | Forward logs to Discord |
| `LOG_DISCORD_WEBHOOK_LEVEL` | `WARNING` | Minimum level forwarded |
| `CONFIG_PATH` | `config.toml` (`/config/config.toml` in the image) | Service config file |
| `RUN_ONCE` | `false` | `true` = one pass, then exit |

`config.toml` (`config.py`, read with `tomllib`):

```toml
[[services.x]]                 # x#1 in logs and notifications
usernames = ["foo", "bar"]     # priority order: "foo" is preferred over "bar"
webhooks = ["https://discord.com/api/webhooks/..."]
claim = true
delay = 30                     # seconds between queries
# plus service-specific keys (e.g. credentials) declared by the service module

[[services.x]]
usernames = ["baz"]
webhooks = ["https://discord.com/api/webhooks/..."]
claim = false
delay = 120
```

- `InstanceConfig` (pydantic, frozen, `extra="forbid"`): `name: str | None`, `usernames: list[str]` (min 1, no duplicates, order = claim priority), `webhooks: list[HttpUrl] = []`, `claim: bool = False`, `delay: float >= 0`.
- A single `[services.x]` table is accepted and treated as one instance.
- Each entry is validated against the owning service's `config_model`, so service-specific keys are typed and unknown keys are rejected.
- Startup fails fast with a `ConfigError` naming the location (e.g. `services.x[1].delay`) for: missing file, unknown service slug (lists known slugs), invalid values, `claim = true` on a service without claim support.
- Warnings (not errors): `delay` below the service's rate-limit floor; instance with no webhooks.
- `config.toml` is added to `.gitignore` (it holds webhooks and credentials).

## Service API (`services/base.py`)

```python
class Service(ABC):
    slug: ClassVar[str]  # config.toml key, e.g. "x"
    name: ClassVar[str]  # display name, e.g. "X"
    min_interval: ClassVar[
        float
    ]  # rate-limit floor, seconds between queries (required)
    color: ClassVar[str | None] = None  # notification accent
    icon_url: ClassVar[str | None] = None
    config_model: ClassVar[type[InstanceConfig]] = InstanceConfig

    def __init__(self, config: InstanceConfig, session: AsyncSession) -> None: ...

    @abstractmethod
    async def check(self, username: str) -> Availability: ...
    async def claim(self, username: str) -> ClaimResult: ...  # optional override
    def profile_url(self, username: str) -> str | None: ...  # optional
    async def setup(self) -> None: ...  # optional (login etc.)
    async def close(self) -> None: ...  # optional
    @staticmethod
    def retry_after(
        response: Response,
    ) -> float | None: ...  # reads Retry-After / X-RateLimit-Reset
```

- `models.py`: `Availability` StrEnum (`AVAILABLE`, `UNAVAILABLE`, `UNKNOWN`); `ClaimResult` frozen dataclass (`success: bool`, `detail: str | None`).
- `__init_subclass__` registers concrete subclasses by slug; missing `slug`/`name`/`min_interval` or a duplicate slug raises at import.
- `services/__init__.py`: `discover()` imports every non-underscore module in the package via `pkgutil.iter_modules`; adding a service is dropping one file in `services/`.
- `supports_claim` is derived from whether the subclass overrides `claim`.

## Rate limits (`ratelimit.py`), enforced by core

Configured `delay` is a preference; the service's limit always wins.

- **Scope:** one `RateLimiter` per service slug, shared by all instances of that service. (Per-credential scope is not built; add a scope hook on `Service` later if a service needs it.)
- **Floor:** queries to a service are spaced by at least `min_interval`, across instances. An instance still sleeps its own `delay`; the limiter adds whatever extra wait is needed.
- **Backoff:** services raise `RateLimited(retry_after: float | None)` on 429 or a service-specific signal. Core pauses the whole service until `retry_after`, or uses capped exponential backoff with jitter when none is given; a successful query resets it.
- A rate-limited query is `UNKNOWN` (never available), logged at `warning`, and retried after the pause.
- Claims skip the floor (rare, time-critical) but wait out an active backoff; `RateLimited` from `claim` triggers the same pause.
- `RateLimiter` takes injectable `clock`/`sleep` so tests run without real waits.

## Runtime (`app.py`, `runner.py`)

`Ballista.run()`:
1. Load `Settings`, configure logging, log name + repo URL.
2. `discover()` services, load and validate `config.toml`.
3. Build one `RateLimiter` per configured service and one `InstanceRunner` per instance.
4. Install SIGINT/SIGTERM handlers that cancel the main task (needed because Python is PID 1 in the container; skipped on Windows, where `KeyboardInterrupt` covers it).
5. Run all runners in an `asyncio.TaskGroup`; exit when all finish (run-once) or on signal.
6. No instances configured: log a warning and exit 0. `ConfigError`: log and exit 1.

`InstanceRunner`:
- Owns its own `AsyncSession`, so cookies and credentials never leak between instances; calls `service.setup()` / `close()` around the loop.
- Loop: for each username: acquire limiter, `check`, handle result, sleep `delay`. Never-ending mode repeats; run-once stops after one pass.
- On `AVAILABLE` with `claim` enabled: claim first, notify after (claiming is time-critical).
- In-memory state per username: notify only on transition to `AVAILABLE`. Claim failure: notify once per availability window, retry next cycle.
- **Priority:** `usernames` is ordered highest priority first and is always checked in that order. Claims within an instance are serialized (one at a time), so two names never race.
- **Upgrade on claim:** when the name at index `i` is claimed, it and every lower-priority name (index > `i`) are dropped from rotation and never claimed. Names above it keep being checked and are claimed if they free up, replacing the earlier claim. The instance ends once its top name is claimed. A failed claim drops nothing, so the next name in order may still be claimed.
- Priority only affects instances with `claim = true`; with `claim = false`, order is just check order.
- Any exception from `check`/`claim`/notify is logged with `logger.opt(exception=e).error(...)` and the loop continues; each runner is wrapped so a crash ends only that instance.

## Logging (`log.py`)

- Replace the default sink with `stdout` at `LOG_LEVEL`.
- `loguru_discord.Intercept.setup()` routes stdlib logging into Loguru (it also guards against recursion during webhook delivery).
- If `LOG_DISCORD_WEBHOOK_URL` is set: `AsyncDiscordSink(url, rich=True, username="Ballista")` entered via `AsyncExitStack` in `Ballista.run()`, added with `level=LOG_DISCORD_WEBHOOK_LEVEL, backtrace=False`; `await logger.complete()` on shutdown. Async sink so log delivery never blocks the event loop.
- Level habits from Moniker: `success` for positive outcomes, `info` for progress, `trace` for raw payloads, `opt(exception=e).error` for failures.

## HTTP (`http.py`)

`create_session()` returns `AsyncSession` with `TimeoutConfiguration(connect=5, read=15)`, `RetryConfiguration(total=2, backoff_factor=0.5, status_forcelist=[502, 503, 504])` and a `Ballista/<version>` User-Agent. 429 is never auto-retried; the rate limiter is the only place that decides.

## Notifications (`notifier.py`)

- Clyde Components v2 message per event (`available`, `claimed`, `claim failed`): `Container(accent_color=service.color)` holding a header `TextDisplay`, a body line (`@username` on service, claim outcome), a `LinkButton` to `profile_url` when present, and a `Markdown.subtext` footer with instance name and `Timestamp`.
- Sent to every webhook of the instance with `await webhook.execute_async(request_policy=RequestPolicy(connect_timeout=5, read_timeout=10, max_rate_limit_retries=3, total_timeout=30))`; Clyde handles Discord's own 429s.
- Send failures are logged per webhook and never raised into the runner.

## Docker

```dockerfile
FROM python:3.15-alpine3.25 AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_DEV=1 UV_PYTHON_DOWNLOADS=0
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-editable
RUN chmod -R a+rX /app/.venv

FROM python:3.15-alpine3.25
COPY --from=builder /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp CONFIG_PATH=/config/config.toml
USER 1000:1000
ENTRYPOINT ["ballista"]
```

- Both stages use the same official Python Alpine image (uv's own Alpine images lag at 3.23), so the venv's interpreter path matches.
- Arbitrary `user:` works because the venv is root-owned and world-readable, bytecode is precompiled, uv is absent at runtime, and nothing writes to disk.
- `.dockerignore`: `.git`, `.venv`, `.env`, `config.toml`, `tests`, caches.
- `compose.yaml` example: `image: ghcr.io/ethanc/ballista:latest`, `user: "1000:1000"`, `read_only: true`, `restart: on-failure`, env block, `./config.toml:/config/config.toml:ro`.

## CI (`.github/workflows/ci.yaml`)

- Triggers: `push` to `main`, `pull_request`.
- Job `test`: `actions/checkout@v7`, `astral-sh/setup-uv` pinned to the v10.4.2 SHA (no floating major tag exists), `uv sync --locked`, `ruff check`, `ruff format --check`, `ty check`, `pytest`.
- Job `build` (needs `test`; `permissions: contents: read, packages: write`): `docker/setup-qemu-action@v4`, `setup-buildx-action@v4`, `login-action@v4` to `ghcr.io` with `GITHUB_TOKEN`, `metadata-action@v6` (`ghcr.io/${{ github.repository }}`, tags `latest` + `sha`; it lowercases the name), `build-push-action@v7` with `platforms: linux/amd64,linux/arm64`, `cache-from/to: type=gha`, `push` only on the `push` event.
- After the first push, the GHCR package is private by default; its visibility must be set to public once in GitHub's package settings (manual step for the user).

## Docs

- `README.md`: Moniker's structure (badges for CI and GHCR, description, supported services: none yet, Setup with env table, `config.toml` reference, Docker with `user:` example, Standalone).
- `.env.example`, `config.example.toml` with placeholder values.
- `AGENTS.md`, written last so it matches the code: what Ballista is, layout map, commands (`uv sync`, `uv run ballista`, `uv run pytest`, `uv run ruff check`, `uv run ruff format`, `uv run ty check`), the stack and what not to swap, code conventions (async, full type hints, docstrings, logging levels), how to add a service (one module in `services/`, subclass `Service`, optional `config_model`, tests with HTTP mocked), config rules (env = app-wide, `config.toml` = per instance, `usernames` order = claim priority with upgrade semantics owned by the runner, not by services), rate-limit rules (set `min_interval` from the service's documented or observed limit; raise `RateLimited` with `retry_after` when given; never sleep-and-retry inside a service; never bypass the shared limiter), container constraints (no runtime writes, arbitrary UID), and git rules (work on the current branch, commit only when asked).

## Tests

pytest + pytest-asyncio, with a `FakeService` registered in `conftest.py` and no network:
- config: valid multi-instance file, single-table form, every `ConfigError` case, service-specific `config_model` keys.
- registry: discovery, duplicate slug, missing class attributes, `supports_claim` detection.
- rate limiter (fake clock): floor shared by two instances, `RateLimited` pauses all instances, backoff growth/cap/reset, claim skips floor but honours backoff.
- runner: notify on transition only, claim before notify, priority (claim at index `i` drops `i` and everything below, higher names still claimed later, instance ends when top name is claimed, failed claim drops nothing), claim failure notifies once, run-once vs loop, exception isolation, `delay` pacing.
- notifier: message built per event; `Webhook.execute_async` patched; failure of one webhook does not stop the others.

## Verification

1. `uv sync`, `uv run ruff check`, `uv run ruff format --check`, `uv run ty check`, `uv run pytest`.
2. `uv run ballista` with no `config.toml`: clear `ConfigError`, exit 1. With an empty `config.toml`: "no instances" warning, exit 0.
3. End-to-end with a throwaway demo service (kept in the scratchpad, not committed) that returns scripted availability and raises `RateLimited` once: run with `RUN_ONCE=true` and two instances (one `claim = true`), confirm pacing, the shared pause, claim-then-notify order, and clean exit. Sends real Discord messages only if the user supplies a test webhook URL.
4. `docker build -t ballista .`, then `docker run --rm --read-only --user 12345:12345 -v <config>:/config/config.toml:ro` with the demo service bind-mounted into `site-packages/ballista/services/`: starts and loops as an arbitrary UID; `docker stop` exits promptly (SIGTERM handled as PID 1).
5. CI workflow can only be confirmed after a push; nothing is committed or pushed unless the user asks, and all work stays on `main`.
