# AGENTS.md

Guidance for coding agents working in this repository.

## What Ballista is

Ballista checks username availability across services, reports results to Discord webhooks, and claims names on services that support it. Each service is one module in `src/ballista/services/`. Users configure any number of independent instances per service in `config.toml`. Shipped services: GitHub, Internet Archive, Mastodon (mastodon.social), Snapchat, Venmo, X and YouTube, all check-only (none claim yet); YouTube takes an optional Data API key.

## Layout

```
src/ballista/
  __init__.py        __version__ (read from package metadata)
  __main__.py        main(): asyncio.run(Ballista().run()), exit code
  app.py             Ballista orchestrator: settings, logging, discovery, config, TaskGroup, signals
  settings.py        Settings (pydantic-settings): env vars and .env
  config.py          config.toml loading: InstanceConfig, Instance, ConfigError, load_config/parse_config
  health.py          serve_health() liveness socket, probe() and `python -m ballista.health` for HEALTHCHECK
  log.py             Loguru setup, stdlib interception, async Discord log sink
  http.py            create_session(): niquests AsyncSession factory
  notifier.py        Event, build_message(), Notifier (Clyde Components v2)
  models.py          Availability, Confidence, ClaimOutcome (StrEnums), ClaimResult (dataclass)
  ratelimit.py       RateLimiter (per service, and per check with its own floor), RateLimited
  runner.py          InstanceRunner: the check/claim/notify loop for one instance
  schema.py          build_schema(): config.toml JSON Schema (config.schema.json)
  services/
    __init__.py      discover(), registry()
    base.py          Service ABC, @check and Check; subclasses register themselves by slug
    archive.py       weak: GET archive.org/metadata/@<name> (the account item, not the screen name)
    github.py        reliable: GET api.github.com/users/<name> (own 60s floor); weak: HEAD github.com/<name>
    mastodon.py      reliable: mastodon.social accounts/lookup API, WebFinger; weak: HEAD /@<name>
    snapchat.py      weak: HEAD snapchat.com/@<name>
    venmo.py         reliable: GET api.venmo.com/v1/users/<name>; weak: HEAD venmo.com/u/<name>
    x.py             reliable: GET api.x.com/i/users/username_available.json (signup validator); weak: HEAD x.com/<name>
    youtube.py       reliable (api_key only): Data API channels?forHandle= (own 9s floor); weak: HEAD youtube.com/@<handle>
tests/               pytest suite; conftest.py holds FakeService, Script, FakeClock, RecordingNotifier,
                     stub_service(), username_errors()
```

## Commands

```sh
uv sync                    # install runtime + dev dependencies
uv run ballista            # run (also: uv run python -m ballista)
uv run pytest              # tests
uv run ruff check          # lint (import sorting)
uv run ruff format         # format
uv run ty check            # type check src/ and tests/
```

All four checks (`ruff check`, `ruff format --check`, `ty check`, `pytest`) must pass; CI runs exactly these.

## Stack (do not swap)

| Concern        | Use                                          | Not                                  |
| -------------- | -------------------------------------------- | ------------------------------------ |
| Python         | 3.15+, always the latest release             | compatibility shims for older Pythons |
| Packaging      | uv, `uv_build` backend, `uv.lock` committed  | pip, poetry, hatch                   |
| HTTP           | niquests `AsyncSession` (from the runner)    | httpx, aiohttp, requests             |
| Logging        | Loguru; `loguru-discord` for the Discord sink | stdlib `logging` directly, print()   |
| Discord        | discord-clyde (`Webhook.execute_async`)      | hand-built webhook JSON              |
| Config         | pydantic / pydantic-settings, `tomllib`      | dataclass parsing, other TOML libs   |
| Lint / types   | ruff, ty                                     | mypy, pyright, black, isort          |
| Tests          | pytest + pytest-asyncio (`asyncio_mode = "auto"`) | unittest                        |

Add a dependency with `uv add <pkg>` (or `uv add --dev`) so `pyproject.toml` and `uv.lock` change together. The container image is Alpine (musl): a new dependency with native code must publish musllinux wheels, because the image has no build tools.

## Python version

Ballista supports only the latest Python release, currently 3.15. When a new version ships, move these together in one change: `requires-python` in `pyproject.toml` (`>=3.N`; ruff and ty infer their target from it), `.python-version`, both `FROM python:3.N-alpine…` lines in the `Dockerfile`, then `uv lock` and all four checks. CI's uv reads `.python-version`. Hold back only if a runtime dependency has no musllinux wheel for the new version, and say so in the change.

## Code conventions

- Async throughout; never block the event loop (no `time.sleep`, no sync HTTP).
- Full type hints on every function, attribute and non-obvious local. ty must pass with no `# type: ignore` / `# ty: ignore`, except where a third-party stub gap forces one, with a comment saying so.
- Target the latest Python (currently 3.15) and use its features freely; never add fallbacks, `sys.version_info` checks or backports for older versions.
- Annotations are lazily evaluated (PEP 649), so do not add `from __future__ import annotations`; import types only needed for annotations under `if TYPE_CHECKING:`. Use PEP 695 syntax (`class Foo[T]`, `type Alias = ...`).
- Docstrings on every module, class and public function; attribute docstrings on config fields.
- Logging levels (Loguru): `success` for positive outcomes (available, claimed), `info` for progress and state changes, `debug` for repeated unchanged results and delivery details, `trace` for raw payloads, `warning` for rate limits and suspect config, `logger.opt(exception=e).error(...)` for failures. Prefix instance-scoped messages with the instance label (`f"{self.label}: ..."`). Tracebacks are logged in full (`backtrace` and `diagnose`) on the console and the Discord log webhook.
- Keep formatting to `ruff format`; keep imports sorted (`ruff check --fix`).

## Availability and claiming

Implemented by `@check` and `Check` in `services/base.py`, `Confidence`, `ClaimOutcome` and `ClaimResult` in `models.py`, and `runner.py`.

### Choosing check methods

When adding or changing a service, look for methods in this order of preference:

1. **Unauthenticated structured API** (a JSON answer from a signup validator or a lookup endpoint): always best. `Confidence.RELIABLE`.
2. **Status code of a page or endpoint** (`HEAD` → 404 / 200): good, not perfect; suspended, reserved and deactivated names also answer "not found". `Confidence.WEAK`.
3. **Authenticated structured API**: `Confidence.RELIABLE`, but not preferred: it needs credentials and puts an account at risk. Declare it with `requires="<field>"` so it runs only on instances that set that config field; never make credentials required to check (a service needs at least one check without `requires`).
4. **HTML scraping**: last resort, always `Confidence.WEAK`. Never write it without the human's explicit approval for that service and that page; ask first, and record the approval and the reason in the module docstring.

Implement every independent method from 1 and 2 that the service offers (and 3 where credentials exist), not only the best one: a second check exists to veto a false "available". Two checks are independent only when they use different endpoints or mechanisms; `HEAD` and `GET` of the same page are one check. Tier by how the answer is obtained, as above, and say in the check's docstring what it cannot see (reserved names, suspended accounts).

### Confidence (check-only instances)

- A service declares one or more checks, each tagged `Confidence.RELIABLE` or `Confidence.WEAK`, most reliable first (`TypeError` at import otherwise). Each check is one query, through the service's shared limiter unless it declares its own `min_interval` (see **Rate-limit rules**). The runner combines them; a service never calls one check from another or weighs results itself.
- Per username, per cycle, checks run in declared order. Any `UNAVAILABLE`, from either tier, settles the name as unavailable and stops the cycle for it, so a taken name costs one query. `UNKNOWN` from a check, or a check skipped for its own rate limit, contributes nothing and the next check runs; all `UNKNOWN` is `UNKNOWN`.
- No `UNAVAILABLE` and at least one RELIABLE `AVAILABLE`: confirmed, notify at once.
- Only WEAK `AVAILABLE` results, however many agree: one step towards the instance's `confirmations` (config key, default 3, minimum 1). The `AVAILABLE` notification is sent when that many consecutive cycles have passed, and is marked low confidence. An `UNKNOWN` cycle neither counts nor resets the streak; `UNAVAILABLE` resets it. A RELIABLE `AVAILABLE` during the streak notifies at once, unmarked.
- One `AVAILABLE` notification per availability window: a low-confidence one is not followed by an upgrade when a RELIABLE check later agrees.
- `RUN_ONCE` has no later cycles, so a WEAK `AVAILABLE` is re-checked within the pass (`delay` apart) until it reaches `confirmations`, stopping at the first result that is not `AVAILABLE`.

### Claiming (`claim = true`)

- **Claim-first is the default.** The runner does not check before claiming: each cycle it calls `claim()` for every name in rotation, in priority order. Fewer requests, and no gap between seeing a name free and taking it.
- `claim()` returns a `ClaimResult` with one of three outcomes:
  - `CLAIMED`: the account now holds the name.
  - `UNAVAILABLE`: the service said the name is taken, reserved or not registrable. Silent: handled like an unavailable check (`info` on change, `debug` when repeated), no notification, next name.
  - `FAILED`: anything else (expired credentials, change quota or cooldown, lockout, captcha, unrecognised rejection). Logged at `error`, `CLAIM_FAILED` sent once per run of consecutive failures for that name (a later `CLAIMED` or `UNAVAILABLE` re-arms it), nothing dropped.
- Return `UNAVAILABLE` only for a rejection the service positively identifies as "name not available". Anything ambiguous is `FAILED`: never let broken credentials pass as a taken name.
- A polling claim is an ordinary query: it obeys `min_interval`, `delay` and pauses. Exhausted rate-limit retries change no state and send nothing.
- **Check-first** is the exception, for services where a blind claim is costly: a rejected attempt counts against a username-change quota, repeated rejections trigger a lockout or captcha, or the claim endpoint is limited far harder than the check. Such a service sets `check_before_claim = True`, with a comment giving the reason. Users may override either way per instance with the `check_before_claim` config key (unset: the service's default; set without `claim = true`: a warning).
- In check-first mode the runner runs only the first declared check each cycle (the next one if that is skipped for its own rate limit) and claims on its first `AVAILABLE`, WEAK or not: no further checks, no `confirmations`. The claim is the authority, and waiting for certainty gives the name away. That claim skips the floor but waits out pauses. A claim that then returns `UNAVAILABLE` is the check's false positive: log it at `info` and carry on.
- With claiming on, `AVAILABLE` is not notified; the events are `CLAIMED`, `CLAIM_FAILED` and `CLAIM_UNCONFIRMED`. The one exception is a name blocked by a higher-priority unconfirmed claim: it is checked, never claimed, and notified under the confidence rules above.
- A service that supports claiming still implements its checks: check-only instances, check-first mode, blocked names and settling a raised claim all use them.

## Adding a service

Read **Availability and claiming** first. Drop one module into `src/ballista/services/` (no registration elsewhere; modules starting with `_` are skipped). Subclass `Service`; it registers itself by `slug` on import.

```python
import re
from urllib.parse import quote

from niquests import Response

from ballista.config import InstanceConfig
from ballista.models import Availability, ClaimResult, Confidence
from ballista.ratelimit import RateLimited
from ballista.services.base import Service, check


class ExampleConfig(InstanceConfig):
    token: str | None = None  # service-specific config.toml key


class Example(Service[ExampleConfig]):
    slug = "example"  # config.toml key: [[services.example]]
    name = "Example"  # display name
    min_interval = 2.0  # rate-limit floor, seconds between queries (required)
    color = "1D9BF0"  # notification accent (optional)
    icon_url = "https://example.com/icon.png"  # notification thumbnail (optional)
    config_model = ExampleConfig  # only when the service has extra keys
    username_pattern = re.compile(r"[A-Za-z0-9_]{1,15}")  # registrable names (optional)
    username_rule = "1-15 letters, digits or underscores"  # the pattern in words
    check_before_claim = False  # True only when a blind claim is costly; say why

    @check(Confidence.RELIABLE)  # declared most reliable first
    async def validator(self, username: str) -> Availability:
        """Signup validator: JSON ``available``. Covers reserved names."""
        response: Response = await self.session.get(
            "https://example.com/api/username_available",
            params={"username": username},
            allow_redirects=False,
        )

        if response.status_code == 429:
            raise RateLimited(self.retry_after(response))

        if response.status_code != 200:
            return Availability.UNKNOWN

        match response.json():
            case {"available": True}:
                return Availability.AVAILABLE
            case {"available": False}:
                return Availability.UNAVAILABLE

        return Availability.UNKNOWN

    @check(Confidence.WEAK)
    async def profile(self, username: str) -> Availability:
        """Profile page status. Suspended accounts also answer 404."""
        response: Response = await self.session.head(
            f"https://example.com/{quote(username)}", allow_redirects=False
        )

        if response.status_code == 429:
            raise RateLimited(self.retry_after(response))

        if response.status_code == 404:
            return Availability.AVAILABLE

        if response.status_code == 200:
            return Availability.UNAVAILABLE

        return Availability.UNKNOWN

    async def claim(
        self, username: str
    ) -> ClaimResult:  # optional: enables claim = true
        ...  # CLAIMED, UNAVAILABLE (positively "name taken") or FAILED

    async def current_username(self) -> str | None:  # required with claim()
        ...

    def profile_url(self, username: str) -> str | None:  # optional: adds a link button
        return f"https://example.com/{username}"
```

- `slug`, `name` and `min_interval` are required; a missing or invalid attribute, or a duplicate slug, raises `TypeError` at import. A subclass defining none of the three is an intermediate base (shared checks or helpers) and is not registered.
- At least one `@check` method is required. `@check(confidence, *, min_interval=None, requires=None)` takes the tier, an optional own rate-limit floor and an optional config field the check needs; the method stays an ordinary method. Checks are inherited; redefining one without `@check` removes it. Pick methods and tiers by **Choosing check methods**; HTML scraping needs the human's explicit approval first. For a profile page, send `HEAD` (bodies run to megabytes) with `allow_redirects=False`, so a moved or interstitial page comes back as `UNKNOWN` instead of a followed 200.
- Set `username_pattern` (matched with `fullmatch`) and `username_rule` whenever the service answers "not found" for names it would never register; otherwise a malformed name is reported available. A configured name that does not match is not fatal: once the file is otherwise valid, each one is logged at `error` (`services.<slug>[i].usernames[j]: not a valid <Name> username; expected <rule> (got '…'); skipping it`) and left out of that instance's in-memory list, priority order kept, until the next start; `config.toml` is never rewritten. An instance left with no usernames is skipped with one more error, and the other instances keep their labels. Check-time code can then assume valid names, but still `quote()` them into URLs.
- `supports_claim` is derived from whether `claim()` is overridden; `claim = true` in config is rejected for services that do not override it.
- `setup()` runs before the first query (log in, fetch tokens); `close()` runs at the end. A failing `setup()` is retried with backoff (it may raise `RateLimited`), so it must be safe to call again; in `RUN_ONCE` mode it is retried 3 times, then the failure ends the instance. Raise only for what a retry can fix: for a permanent problem with one check's credential, call `self.disable_check(name, reason)` (no secrets in `reason`); the runner logs it once at `error` and runs the other checks.
- `current_username()` is required whenever `claim()` is overridden (`TypeError` at import otherwise): return the name the account holds now, or None if the service cannot say. The runner uses it at startup to restore the held name, and to settle a `claim()` that raised: right after it, and again each time the name is seen unavailable, so a name another account won becomes a failed claim instead of blocking forever. The runner owns and closes `self.session`, one per instance, so cookies and credentials never leak between instances.
- Return `UNKNOWN` for ambiguous responses; never guess `AVAILABLE`. Other exceptions from a check are logged by the runner and count as `UNKNOWN`. From `claim()`, return `FAILED` for a rejection that is not positively "name taken", and let unexpected errors raise: an exception leaves the outcome unknown, the runner settles it with `current_username()` or a re-check, and until settled it claims no lower-priority name. The exception's type and message are sent in full as the notification detail.
- Services are stateless with respect to priority, notifications and pacing; the runner owns all of that.
- Add tests in `tests/test_<slug>.py` with HTTP mocked (no network in tests). `stub_service(Service, monkeypatch, status, headers, body, config={...})` from `tests.conftest` builds the service (with any extra config keys) on a session whose every request returns that status, headers and body, and records what was sent (`Sent(method, url, params, allow_redirects)`, plus the request `headers`, which equality ignores); `username_errors(slug, name)` returns the startup errors for one name. Cover each status mapping of every check, each `claim()` outcome, the rate-limit signal and its `retry_after`, and names on both sides of `username_pattern`.

## Secrets

- Only service credentials (tokens, passwords, cookies, API keys) are secrets. Never log them or put them in notifications, exception messages or URLs that end up in either.
- Discord webhook URLs are not secrets: they are cheap to reroll, so logs, tracebacks, startup errors and notifications may show them. Still keep them out of the repository.
- Type every credential field in a service's `config_model` as `pydantic.SecretStr` (call `.get_secret_value()` only where the request is built). Its repr is masked, so it stays hidden in `diagnose` tracebacks and in config errors, which otherwise show the rejected value.
- Errors at startup name the key and the bad value (`describe_input()` in `config.py`), except for secret fields and whole tables.

## Configuration rules

- Environment variables (`settings.py`) are app-wide only: logging, `CONFIG_PATH`, `RUN_ONCE`. Anything per service or per instance goes in `config.toml`.
- `config.toml` holds `[[services.<slug>]]` instances (a single `[services.<slug>]` table is one instance). Instances have no configurable name: always refer to one as `<slug>#<n>` (`Instance.label`, `n` from 1 in file order) in logs, notifications and docs. Every entry is validated against the service's `config_model` (`extra="forbid"`, frozen). All errors are collected and reported together with their location (`services.x[1].delay`); startup fails on any error. The one exception is a username that breaks the service's `username_pattern`: it is logged and skipped (see Adding a service).
- `usernames` order is claim priority, highest first. The upgrade semantics live in `runner.py`, not in services: claiming index `i` drops `i` and everything after it; earlier names keep being checked and replace the claim if they free up; the instance ends when index 0 is claimed; a failed or unavailable claim drops nothing. With `claim = false`, order is only check order.
- Notifications (`Event`: available, claimed, claim failed, claim unconfirmed) fire on transitions only: to available, once confident (see **Confidence**); claim failure once per run of consecutive failures; unconfirmed claim once until settled. `UNKNOWN` never changes the last known state.
- Unconfirmed claims: when `claim()` raises, the runner asks `current_username()`, then re-checks the name (still available on any check means the claim failed). If neither settles it, it sends one `CLAIM_UNCONFIRMED`, only checks and reports (never claims) lower-priority names, and keeps trying the name: `CLAIMED` settles it, and each time it is seen unavailable (a claim returning `UNAVAILABLE`, or a check in check-first mode) the runner asks `current_username()` again, sending `CLAIMED` or `CLAIM_FAILED` once it knows.
- `check_before_claim` and `confirmations` are common instance keys (on `InstanceConfig`), not per-service ones.
- Restarts: claim progress lives only in memory. At startup (with `claim = true`) the runner calls `current_username()` and holds the matching name, dropping it and everything after it. If the service returns None, it logs a warning and starts with every name in rotation. If the call raises (a rate limit, a network error), it is retried with backoff like `setup()` (3 times in `RUN_ONCE` mode, then the instance ends): an error must never put a held name's lower-priority names back in rotation.
- `config.toml` is gitignored (it holds webhooks and credentials); document new keys in `config.example.toml` and `README.md`.
- `config.schema.json` (draft-07, referenced by `#:schema` in `config.example.toml`) is generated from the registry and each `config_model`. Regenerate it with `uv run python -m ballista.schema config.schema.json` after adding a service or changing a config model; `tests/test_schema.py` fails when it is stale. Field descriptions come from attribute docstrings, so write them for users.

## Documentation

- `README.md` is for people running Ballista: what it does, supported services, setup, and every `config.toml` key and env var, in plain language. No internals (runner state, settling logic, limiter behaviour, error formats, module names); those belong here.
- Update `README.md` only for user-visible changes: a new or removed service, config key, env var or feature, or changed setup. Internal changes update this file only.
- Keep the README short: one line per key in its tables, a sentence or two per behaviour. List each new service under **Supported services** with any extra keys it accepts.

## Rate-limit rules

- Set `min_interval` from the service's documented limit, or from observed behaviour when undocumented (err on the slow side). It is shared by every instance of the service.
- A check whose endpoint is limited far harder than the rest of the service (GitHub's REST API: 60 requests an hour) declares its own `@check(..., min_interval=...)`. It gets its own limiter, shared by every instance: its rate limits pause only it, and the runner skips it (it counts as `UNKNOWN`) whenever that limiter is paused or has no free slot, instead of waiting, so the other checks keep the service moving. Within an instance its slots rotate: a name that had the check waits until the instance's other names have had it. A skipped or rate-limited own-limiter check is not retried within the cycle.
- On HTTP 429 or a service-specific throttle signal, raise `RateLimited(retry_after)`, passing `Service.retry_after(response)` (it reads `Retry-After`, and numeric or ISO 8601 `X-RateLimit-Reset` / `X-Rate-Limit-Reset`) or the service's own hint. The core pauses the limiter the query went through (every instance of that service, or of that check), uses exponential backoff with jitter when no usable hint is given (hints under 1s count as missing; hints are capped at one hour), and, on the shared limiter, retries the query after the pause. Consecutive rate limits are counted per instance and limiter; only the pause is shared.
- Never sleep and retry inside a service, never call the session in a loop to "try again", and never bypass the shared `RateLimiter`. The session's automatic retries cover only 502/503/504 and connection errors; 429 is never retried there.
- A configured `delay` is a preference; the limiter always enforces the floor and active pauses on top of it. A claim-first (polling) claim is paced like a check; only a claim that follows an `AVAILABLE` check skips the floor, and it still waits out pauses.
- Every declared check is its own query against the floor, so a name that passes two checks takes two intervals. Account for that when setting `min_interval`, not by skipping the limiter.

## Container constraints

- The image (`Dockerfile`) is two-stage `python:3.15-alpine3.25`; uv exists only in the builder. `compose.yaml` uses `restart: on-failure` because a clean exit (run-once pass, every top name claimed) must not restart. The runtime runs `ballista` as PID 1 with SIGINT/SIGTERM handled in `app.py`.
- It must run as any UID (`user:` in compose) with a read-only root filesystem: write nothing to disk at runtime (no caches, state files or bytecode; `HOME=/tmp`). Keep state in memory.
- Configuration arrives via env vars and a read-only `/config/config.toml` mount.
- `HEALTHCHECK` runs `python -m ballista.health`, which connects to the abstract Unix socket `\0ballista-health` (Linux only: no file, no port, any UID) and expects `ok\n`. The app serves it from `_main` once logging is set up; the reply is written by the event loop, so a blocked loop turns the container unhealthy. If the address is taken (two Ballistas in one network namespace, e.g. `network_mode: host`), the second logs a warning and serves nothing.

## Testing

- `tests/conftest.py` registers `FakeService` (slug `fake`, one RELIABLE `lookup` check, claim support with `check_before_claim = True`, a scripted `current_username()`, `FakeConfig` with a `token` key) and `NoClaimService` (slug `noclaim`, one WEAK check). Script behaviour per username with the `script` fixture; drive time with the `clock` fixture (`FakeClock`, whose `sleep` advances virtual time); capture logs with the `logs` fixture; record notifications with `RecordingNotifier` (`low_confidence` lists the names notified as such). `tests/test_runner.py` has a `tiered` fixture: a claim-first service with a RELIABLE `api` check (own 60s floor) and a WEAK `page` check, scripted as `api:<name>` and `page:<name>`.
- The autouse `isolated_registry` fixture undoes services registered inside a test, so tests may define throwaway `Service` subclasses (inside the test or a fixture, not at module level). `conftest.py` calls `discover()` at import so the shipped services are registered in every snapshot; `registry()` in tests therefore holds them as well as `fake` and `noclaim`.
- `tests` is a package: import helpers with `from tests.conftest import ...`.
- Never make real network calls in tests; patch `Webhook.execute_async` for notifier tests.

## Git

- Work on the currently checked-out branch; do not create branches unless explicitly asked.
- Commit only when asked. Never commit `config.toml`, `.env`, or anything containing webhook URLs or credentials.
- Write commit messages in [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/) style (earlier history predates this):

  ```
  <type>(<scope>)!: <description>

  <body>

  <footer>
  ```

  - `type`: `feat` (new behaviour, including a new service), `fix`, `refactor`, `perf`, `test`, `docs`, `build` (packaging, `pyproject.toml`, `uv.lock`, `Dockerfile`), `ci`, `chore`, `revert`.
  - `scope` (optional): the module or area touched, e.g. `runner`, `notifier`, `ratelimit`, `config`, `log`, `services`, or a service slug for a single service (`feat(x): add X service`), `docker`, `deps`.
  - `description`: imperative mood, lowercase first word, no trailing period, the whole header at most 72 characters.
  - `body` (optional): what changed and why, wrapped at 72 characters.
  - Breaking changes (to `config.toml` keys, env vars, the `Service` API or container behaviour): add `!` after the type or scope, and a `BREAKING CHANGE: <what users must do>` footer.
  - One logical change per commit. A dependency bump is `build(deps): bump <pkg> to <version>`.
