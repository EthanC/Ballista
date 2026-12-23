# Ballista

[![CI](https://img.shields.io/github/actions/workflow/status/EthanC/Ballista/ci.yaml?branch=main&label=CI)](https://github.com/EthanC/Ballista/actions/workflows/ci.yaml) [![Container Image](https://img.shields.io/badge/ghcr.io-ethanc%2Fballista-blue?logo=docker&logoColor=white)](https://github.com/EthanC/Ballista/pkgs/container/ballista)

Ballista watches for usernames to become available, notifies you on Discord, and can claim them for you.

-   Watch as many usernames as you like, on as many accounts per service as you like.
-   List names in order of preference: Ballista claims the best one it can get, and keeps trying for better ones.
-   Run it continuously, or once on a schedule.

**Supported services:**

| Service                                  | Key        | Usernames                                                                                 |
| ---------------------------------------- | ---------- | ----------------------------------------------------------------------------------------- |
| [GitHub](https://github.com/)            | `github`   | 1-39 letters, digits or single hyphens, not starting or ending with one.                  |
| [Internet Archive](https://archive.org/) | `archive`  | Usernames without the `@`: 5-99 letters, digits, `-` or `_`.                              |
| [Mastodon](https://mastodon.social/)     | `mastodon` | 1-30 letters, digits or underscores. Checks mastodon.social only.                         |
| [Snapchat](https://www.snapchat.com/)    | `snapchat` | 3-15 letters, digits, `-`, `_` or `.`; starts with a letter, ends with a letter or digit. |
| [Venmo](https://venmo.com/)              | `venmo`    | 5-30 letters, digits, `-` or `_`.                                                         |
| [X](https://x.com/)                      | `x`        | 5-15 letters, digits or `_`.                                                              |
| [YouTube](https://www.youtube.com/)      | `youtube`  | Handles without the `@`: 3-30 letters, digits, `_`, `-` or `.`.                           |

None of them support claiming yet. YouTube optionally takes an `api_key` ([YouTube Data API v3](https://developers.google.com/youtube/v3/getting-started) key) to confirm handles faster; each check uses one of its 10,000 free daily quota units. Ballista logs an error for each username that breaks the service's rules and skips it (`config.toml` is left as is). Except on X, a name still held back after its account was deleted or suspended (Snapchat never releases these) can be reported available. On the Internet Archive, Ballista checks the `@username`, which is set from the screen name at signup and never changes; a screen name another account took by renaming is not seen, so results there are always low confidence.

## Setup

You need a `config.toml` describing what to watch. A [Discord Webhook](https://support.discord.com/hc/en-us/articles/228383668-Intro-to-Webhooks) is recommended for notifications, but not required.

### Docker (Recommended)

Create a `config.toml` (see below), adjust this `compose.yaml`, then run `docker compose up -d`.

```yaml
services:
  ballista:
    container_name: ballista
    image: ghcr.io/ethanc/ballista:latest
    user: "1000:1000"
    read_only: true
    restart: on-failure
    environment:
      LOG_LEVEL: INFO
      LOG_DISCORD_WEBHOOK_URL: https://discord.com/api/webhooks/YYYYYYYY/YYYYYYYY
      LOG_DISCORD_WEBHOOK_LEVEL: WARNING
      RUN_ONCE: "false"
    volumes:
      - ./config.toml:/config/config.toml:ro
```

### Standalone

Requires [Python 3.15](https://www.python.org/) or newer and [uv](https://github.com/astral-sh/uv).

1. Install dependencies: `uv sync`
2. Copy `.env.example` to `.env` and `config.example.toml` to `config.toml`, then fill them in.
3. Start Ballista: `uv run ballista`

## Configuration

### config.toml

Each `[[services.<service>]]` block is one account to watch with. Repeat the block to add more. See [`config.example.toml`](config.example.toml).

```toml
[[services.github]]
usernames = ["first", "second", "third"]
webhooks = ["https://discord.com/api/webhooks/XXXXXXXX/XXXXXXXX"]
delay = 30
```

| Key                  | Required | Description                                                                                                                          |
| -------------------- | -------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `usernames`          | Yes      | Usernames to watch, most wanted first.                                                                                               |
| `delay`              | Yes      | Seconds between checks. Ballista slows down further if the service requires it.                                                      |
| `webhooks`           | No       | Discord Webhook URLs to notify.                                                                                                      |
| `claim`              | No       | Claim names as soon as they are available, where supported. Defaults to `false`.                                                     |
| `check_before_claim` | No       | With `claim`, check that a name is available before trying to claim it. Defaults to the service's choice.                            |
| `confirmations`      | No       | Times in a row a name must look available before you are notified, when it can only be checked with low confidence. Defaults to `3`. |

Some services need extra keys, such as login credentials. Ballista checks the whole file at startup and lists anything it doesn't accept.

For completion and validation in your editor, keep the `#:schema` line from `config.example.toml` at the top of `config.toml`; it works with TOML language servers such as Taplo (Even Better TOML) and Tombi.

Logs and notifications refer to each block as `<service>#<n>`, numbered from 1 in file order (for example `github#2` is the second `github` block).

**How claiming works:** Ballista tries to claim each name straight away rather than checking it first, which saves requests and time (some services check first because a failed claim costs something there; `check_before_claim` overrides that). When Ballista claims a name, it stops watching every name listed after it. Names listed before it are still watched, and if one becomes available, Ballista claims it instead. Once the first name is claimed, that block is done.

**After a restart**, Ballista asks the service which name the account already holds and picks up from there. If the service can't tell it, Ballista logs a warning and watches every name again; remove the claimed name and everything after it from `usernames` to be safe.

You get a notification when a name becomes available, is claimed, or fails to claim; not on every check. With claiming on, you hear about claims rather than availability.

Where it can, Ballista checks a name more than one way and stays quiet if any check says it is taken. A name that only low-confidence checks can see (a missing profile page can also mean a suspended account) is reported once it has looked available `confirmations` times in a row, marked as low confidence; with `RUN_ONCE`, it is re-checked right away instead.

### Environment Variables

Set these in the environment or in a `.env` file.

| Variable                    | Default       | Description                                                                  |
| --------------------------- | ------------- | ---------------------------------------------------------------------------- |
| `LOG_LEVEL`                 | `INFO`        | Minimum log level shown in the console.                                      |
| `LOG_DISCORD_WEBHOOK_URL`   | unset         | Discord Webhook URL that receives logs.                                      |
| `LOG_DISCORD_WEBHOOK_LEVEL` | `WARNING`     | Minimum log level sent to the Discord Webhook.                               |
| `CONFIG_PATH`               | `config.toml` | Path to `config.toml` (`/config/config.toml` in the container image).        |
| `RUN_ONCE`                  | `false`       | `true` checks every name once and exits, for use with a scheduler.           |
