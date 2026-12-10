"""Run one configured service instance: check, claim, notify, repeat."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from loguru import logger
from niquests import AsyncSession

from ballista.config import Instance, InstanceConfig
from ballista.http import create_session
from ballista.models import Availability, ClaimOutcome, ClaimResult, Confidence
from ballista.notifier import Event, Notifier
from ballista.ratelimit import RateLimited, RateLimiter
from ballista.services.base import Check, Service

MAX_RATE_LIMIT_RETRIES: int = 3
"""Times one query is retried after a rate limit before it counts as UNKNOWN."""

SHARED: str = ""
"""Strike-count key of the service's shared limiter; a check with its own limiter
counts its strikes under its name."""


@dataclass(frozen=True, slots=True)
class Unconfirmed:
    """A claim that raised and whose outcome could not be settled."""

    detail: str
    """The error the claim raised, as ``Type: message``."""


@dataclass(frozen=True, slots=True)
class Verdict:
    """A username's checks in one cycle, combined."""

    availability: Availability
    """``UNAVAILABLE`` if any check said so, else ``AVAILABLE`` if any did, else
    ``UNKNOWN``."""

    confidence: Confidence | None = None
    """For ``AVAILABLE``: ``RELIABLE`` when a reliable check said so, else ``WEAK``."""


class InstanceRunner:
    """Drive one instance through its usernames, in priority order.

    * Usernames are visited in configured order, with ``delay`` seconds between
      them (stretched by the service's shared rate limiter when needed).
    * Checks: a name's checks run most reliable first; the first ``UNAVAILABLE``
      settles it. One reliable ``AVAILABLE`` (and no ``UNAVAILABLE``) is notified at
      once; weak ones only after ``confirmations`` such cycles in a row, marked low
      confidence. ``UNKNOWN`` never changes the last known state. Notifications fire
      on transitions only.
    * A check with its own floor has its own limiter, and is skipped (not waited
      for) while that limiter is paused or has no free slot.
    * With ``claim`` enabled the runner claims instead of notifying availability.
      By default it claims every name in rotation straight away (claim-first); in
      check-first mode it claims a name once its first check says it is available.
      A claim returns ``CLAIMED`` (the name at index ``i`` is held: it and every
      lower-priority name are dropped, higher ones stay in rotation),
      ``UNAVAILABLE`` (handled like an unavailable check) or ``FAILED`` (notified
      once per run of failures, nothing dropped). The instance ends once its top
      name is claimed.
    * A claim that raised has an unknown outcome (the request may have gone through).
      It is settled by asking the service which name the account holds, or failing
      that by re-checking the name: still available means the claim failed. While it
      stays unsettled, lower-priority names are checked and notified but never
      claimed, and each time the name is seen unavailable the service is asked
      again, so a name someone else won is settled as a failed claim.
    * State lives in memory. At startup the held name is restored from
      ``Service.current_username()``.
    * ``setup()`` failures are retried with backoff; in run-once mode only
      ``MAX_RATE_LIMIT_RETRIES`` times, then the failure ends the instance.
    """

    def __init__(
        self,
        instance: Instance,
        limiter: RateLimiter,
        *,
        check_limiters: Mapping[str, RateLimiter] | None = None,
        run_once: bool = False,
        notifier: Notifier | None = None,
        session_factory: Callable[[], AsyncSession] = create_session,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Prepare the runner; no I/O happens until ``run()``.

        ``limiter`` is the service's shared limiter. ``check_limiters`` holds the
        limiters of checks with their own floor, by check name; such a check missing
        from it uses the shared limiter.
        """
        config: InstanceConfig = instance.config

        self.instance: Instance = instance
        self.label: str = instance.label
        self.limiter: RateLimiter = limiter
        self.check_limiters: dict[str, RateLimiter] = dict(check_limiters or {})
        self.run_once: bool = run_once
        self.notifier: Notifier = (
            notifier
            if notifier is not None
            else Notifier([str(url) for url in config.webhooks], instance.label)
        )

        self._session_factory: Callable[[], AsyncSession] = session_factory
        self._sleep: Callable[[float], Awaitable[None]] = sleep
        self._checks: list[Check] = [
            check
            for check in instance.service.checks
            if check.requires is None or getattr(config, check.requires) is not None
        ]
        self._check_first: bool = (
            config.check_before_claim
            if config.check_before_claim is not None
            else instance.service.check_before_claim
        )
        self._priority: dict[str, int] = {
            username: index for index, username in enumerate(config.usernames)
        }
        self._active: list[str] = list(config.usernames)
        self._state: dict[str, Availability] = {}
        self._streak: dict[str, int] = {}
        self._claim_failure_notified: set[str] = set()
        self._unconfirmed: set[str] = set()
        self._held: str | None = None
        self._strikes: dict[str, int] = {}
        self._served: dict[str, set[str]] = {}

    @property
    def active(self) -> list[str]:
        """Usernames still in rotation, highest priority first."""
        return list(self._active)

    @property
    def held(self) -> str | None:
        """The username this instance has claimed most recently, if any."""
        return self._held

    @property
    def unconfirmed(self) -> set[str]:
        """Usernames whose claim raised and whose outcome is still unknown."""
        return set(self._unconfirmed)

    @property
    def finished(self) -> bool:
        """True once no usernames remain in rotation (the top name was claimed)."""
        return not self._active

    async def run(self) -> None:
        """Run until the pass completes (run-once), the top name is claimed, or cancelled."""
        service_name: str = self.instance.service.name
        mode: str = (
            f", claiming enabled ({'check first' if self._check_first else 'claim first'})"
            if self.instance.config.claim
            else ""
        )

        logger.info(
            f"{self.label}: watching {len(self._active)} {service_name} username(s){mode}"
        )

        async with self._session_factory() as session:
            service: Service[Any] = self.instance.service(self.instance.config, session)

            try:
                await self._setup(service)
                self._drop_disabled_checks(service)
                await self._adopt_held(service)
                await self._loop(service)
            finally:
                try:
                    await service.close()
                except Exception as e:
                    logger.opt(exception=e).error(
                        f"{self.label}: failed to close {service_name}"
                    )

        if self.finished:
            logger.success(
                f"{self.label}: top-priority username @{self._held} claimed; instance finished"
            )

    async def _setup(self, service: Service[Any]) -> None:
        """Run ``service.setup()``, retrying with backoff until it succeeds.

        A transient failure at startup (rate limit, DNS blip) must not end the
        instance for good while the process keeps running. In run-once mode it is
        retried ``MAX_RATE_LIMIT_RETRIES`` times, then raised so the instance stops
        and the process exits non-zero.
        """
        attempt: int = 0

        while True:
            if attempt:
                await self.limiter.acquire()

            try:
                await service.setup()
            except RateLimited as e:
                if self.run_once and attempt >= MAX_RATE_LIMIT_RETRIES:
                    raise

                self._rate_limited(
                    service, e, "setting up", outcome="retrying after the pause"
                )
            except Exception as e:
                if self.run_once and attempt >= MAX_RATE_LIMIT_RETRIES:
                    raise

                pause: float = self.limiter.backoff(attempt + 1)

                logger.opt(exception=e).error(
                    f"{self.label}: failed to set up {service.name}; "
                    f"retrying in {pause:.1f}s"
                )

                await self._sleep(pause)
            else:
                self._strikes[SHARED] = 0

                return

            attempt += 1

    def _drop_disabled_checks(self, service: Service[Any]) -> None:
        """Stop running the checks the service turned off in ``setup()``."""
        for check in list(self._checks):
            if (reason := service.disabled_checks.get(check.name)) is None:
                continue

            self._checks.remove(check)

            logger.error(
                f"{self.label}: {service.name}'s {check.name} check is disabled: "
                f"{reason}"
            )

    async def _adopt_held(self, service: Service[Any]) -> None:
        """Resume from a name the account already holds (claimed before a restart).

        Without this, names dropped by an earlier claim would return to rotation and
        a lower-priority one could replace the name already held.
        """
        if not self.instance.config.claim:
            return

        current: str | None = await self._startup_username(service)

        if current is None:
            logger.warning(
                f"{self.label}: {service.name} cannot say which username the "
                "account holds; starting with every username in rotation"
            )

            return

        if (username := self._match(current)) is None:
            return

        self._hold(username)

        logger.info(
            f"{self.label}: already holds @{username} on {service.name}; "
            f"watching {len(self._active)} higher-priority username(s)"
        )

    async def _startup_username(self, service: Service[Any]) -> str | None:
        """Ask which username the account holds, retrying until the service answers.

        An error here must not count as "unknown": with every name back in
        rotation, a lower-priority name could replace the one already held. Only
        an answer of None does. In run-once mode it is retried
        ``MAX_RATE_LIMIT_RETRIES`` times, then raised so the instance stops.
        """
        attempt: int = 0

        while True:
            await self.limiter.acquire()

            try:
                current: str | None = await service.current_username()
            except RateLimited as e:
                if self.run_once and attempt >= MAX_RATE_LIMIT_RETRIES:
                    raise

                self._rate_limited(
                    service,
                    e,
                    "reading the current username",
                    outcome="retrying after the pause",
                )
            except Exception as e:
                if self.run_once and attempt >= MAX_RATE_LIMIT_RETRIES:
                    raise

                pause: float = self.limiter.backoff(attempt + 1)

                logger.opt(exception=e).error(
                    f"{self.label}: failed to read the current username on "
                    f"{service.name}; retrying in {pause:.1f}s"
                )

                await self._sleep(pause)
            else:
                self._strikes[SHARED] = 0

                return current

            attempt += 1

    async def _current_username(self, service: Service[Any]) -> str | None:
        """Ask the service which username the account holds; errors become None."""
        await self.limiter.acquire()

        try:
            current: str | None = await service.current_username()
        except RateLimited as e:
            self._rate_limited(
                service,
                e,
                "reading the current username",
                outcome="giving up for this cycle",
            )

            return None
        except Exception as e:
            logger.opt(exception=e).error(
                f"{self.label}: failed to read the current username on {service.name}"
            )

            return None

        self._strikes[SHARED] = 0

        return current

    def _match(self, username: str) -> str | None:
        """Find the configured username equal to ``username``, ignoring case."""
        folded: str = username.casefold()

        return next(
            (name for name in self._priority if name.casefold() == folded), None
        )

    def _hold(self, username: str) -> str | None:
        """Record ``username`` as held, dropping it and every lower-priority name.

        Returns the name it replaces, if any.
        """
        replaced: str | None = self._held
        rank: int = self._priority[username]

        self._held = username
        self._active = [name for name in self._active if self._priority[name] < rank]
        self._unconfirmed = {
            name for name in self._unconfirmed if self._priority[name] < rank
        }

        for name in self._priority:
            if self._priority[name] >= rank:
                self._state.pop(name, None)
                self._streak.pop(name, None)
                self._claim_failure_notified.discard(name)

        return replaced

    def _blocking(self, username: str) -> str | None:
        """Return a higher-priority name whose unconfirmed claim blocks ``username``."""
        rank: int = self._priority[username]

        return next(
            (name for name in self._unconfirmed if self._priority[name] < rank), None
        )

    async def _loop(self, service: Service[Any]) -> None:
        """Cycle through the active usernames until done."""
        first: bool = True

        while self._active:
            for username in list(self._active):
                if username not in self._active:
                    continue

                if not first:
                    await self._sleep(self.instance.config.delay)

                first = False

                await self._process(service, username)

                if self.finished:
                    return

            if self.run_once:
                return

    async def _process(self, service: Service[Any], username: str) -> None:
        """Check or claim one username, as the instance's mode says."""
        if not self.instance.config.claim:
            await self._watch(service, username)
        elif (blocking := self._blocking(username)) is not None:
            await self._watch(service, username, blocking=blocking)
        elif self._check_first:
            await self._check_then_claim(service, username)
        else:
            logger.debug(f"{self.label}: claiming @{username} on {service.name}")

            await self._act_on_claim(
                service,
                username,
                await self._claim(service, username, immediate=False),
                checked=False,
            )

    async def _watch(
        self, service: Service[Any], username: str, *, blocking: str | None = None
    ) -> None:
        """Run every check of a username and notify once confident it is available.

        In run-once mode there are no later cycles to confirm a low-confidence
        result in, so the name is re-checked now (``delay`` apart) until it is
        confirmed, stopping at the first result that is not ``AVAILABLE``.
        """
        while True:
            verdict: Verdict = await self._evaluate(service, username)
            pending: bool = await self._report(
                service, username, verdict, blocking=blocking
            )

            if not (self.run_once and pending):
                return

            await self._sleep(self.instance.config.delay)

    async def _report(
        self,
        service: Service[Any],
        username: str,
        verdict: Verdict,
        *,
        blocking: str | None,
    ) -> bool:
        """Act on a verdict; return True while a low-confidence streak is pending."""
        if verdict.availability is Availability.UNKNOWN:
            logger.debug(
                f"{self.label}: availability of @{username} on {service.name} is unknown"
            )

            return False

        if verdict.availability is Availability.UNAVAILABLE:
            await self._seen_unavailable(service, username)

            return False

        # Seen available again: an unconfirmed claim of this name did not go through.
        self._unconfirmed.discard(username)

        if self._state.get(username) is Availability.AVAILABLE:
            logger.debug(
                f"{self.label}: @{username} is still available on {service.name}"
            )

            return False

        if verdict.confidence is Confidence.RELIABLE:
            await self._announce(service, username, blocking=blocking, weak=False)

            return False

        streak: int = self._streak.get(username, 0) + 1
        needed: int = self.instance.config.confirmations

        if streak < needed:
            self._streak[username] = streak

            logger.info(
                f"{self.label}: @{username} looks available on {service.name} "
                f"({streak} of {needed} low-confidence results in a row)"
            )

            return True

        await self._announce(service, username, blocking=blocking, weak=True)

        return False

    async def _announce(
        self, service: Service[Any], username: str, *, blocking: str | None, weak: bool
    ) -> None:
        """Record a name as available and send the ``AVAILABLE`` notification."""
        self._state[username] = Availability.AVAILABLE
        self._streak.pop(username, None)

        logger.success(
            f"{self.label}: @{username} is available on {service.name}"
            f"{' (low confidence)' if weak else ''}"
        )

        if blocking is not None:
            logger.warning(
                f"{self.label}: not claiming @{username} while the claim of "
                f"@{blocking} is unconfirmed"
            )

        await self._notify(Event.AVAILABLE, service, username, low_confidence=weak)

    async def _seen_unavailable(
        self, service: Service[Any], username: str, *, after_check: bool = False
    ) -> None:
        """Record a name as unavailable, ending its availability window.

        ``after_check`` marks a claim that said so right after a check said the
        name was available: that check's false positive.
        """
        previous: Availability | None = self._state.get(username)

        self._state[username] = Availability.UNAVAILABLE
        self._streak.pop(username, None)
        self._claim_failure_notified.discard(username)

        if after_check:
            logger.info(
                f"{self.label}: @{username} looked available on {service.name}, "
                "but the claim says it is not"
            )
        else:
            log = (
                logger.info
                if previous is not Availability.UNAVAILABLE
                else logger.debug
            )
            log(f"{self.label}: @{username} is unavailable on {service.name}")

        if username in self._unconfirmed:
            await self._resettle(service, username)

    async def _check_then_claim(self, service: Service[Any], username: str) -> None:
        """Run the first check that is not skipped; claim the name if it is available."""
        result: Availability | None = None

        for check in self._checks:
            if (result := await self._run_check(service, check, username)) is not None:
                break

        if result is None or result is Availability.UNKNOWN:
            logger.debug(
                f"{self.label}: availability of @{username} on {service.name} is unknown"
            )

            return

        if result is Availability.UNAVAILABLE:
            await self._seen_unavailable(service, username)

            return

        # Seen available again: an unconfirmed claim of this name did not go through.
        self._unconfirmed.discard(username)

        previous: Availability | None = self._state.get(username)
        self._state[username] = Availability.AVAILABLE

        log = logger.success if previous is not Availability.AVAILABLE else logger.info
        log(f"{self.label}: @{username} is available on {service.name}; claiming")

        await self._act_on_claim(
            service,
            username,
            await self._claim(service, username, immediate=True),
            checked=True,
        )

    async def _resettle(self, service: Service[Any], username: str) -> None:
        """Settle an unconfirmed claim of a name now seen unavailable.

        Either this account holds it (the claim went through) or someone else does
        (it failed). Stays unconfirmed only while the service cannot say which.
        """
        current: str | None = await self._current_username(service)

        if current is None:
            logger.debug(
                f"{self.label}: the claim of @{username} on {service.name} is still "
                "unconfirmed"
            )

            return

        self._unconfirmed.discard(username)

        if current.casefold() == username.casefold():
            replaced: str | None = self._hold(username)

            logger.success(
                f"{self.label}: confirmed the claim of @{username} on {service.name}"
                f"{f', replacing @{replaced}' if replaced else ''}"
            )

            await self._notify(
                Event.CLAIMED,
                service,
                username,
                detail="Confirmed after an unconfirmed claim",
                replaced=replaced,
            )

            return

        logger.warning(
            f"{self.label}: @{username} on {service.name} was taken by another "
            "account; the unconfirmed claim failed"
        )

        await self._notify(
            Event.CLAIM_FAILED, service, username, detail="Taken by another account"
        )

    async def _evaluate(self, service: Service[Any], username: str) -> Verdict:
        """Run the instance's checks in order and combine their results.

        The first ``UNAVAILABLE`` ends the run. Skipped checks count as ``UNKNOWN``.
        """
        reliable: bool = False
        weak: bool = False

        for check in self._checks:
            result: Availability | None = await self._run_check(
                service, check, username
            )

            if result is Availability.UNAVAILABLE:
                return Verdict(Availability.UNAVAILABLE)

            if result is Availability.AVAILABLE:
                if check.confidence is Confidence.RELIABLE:
                    reliable = True
                else:
                    weak = True

        if reliable:
            return Verdict(Availability.AVAILABLE, Confidence.RELIABLE)

        if weak:
            return Verdict(Availability.AVAILABLE, Confidence.WEAK)

        return Verdict(Availability.UNKNOWN)

    async def _run_check(
        self, service: Service[Any], check: Check, username: str
    ) -> Availability | None:
        """Run one check; errors become ``UNKNOWN``, and None means it was skipped.

        A check on the shared limiter waits for its slot and is retried after a
        rate limit. A check with its own limiter runs only if a slot is free now,
        and a rate limit pauses only that check.
        """
        own: RateLimiter | None = (
            self.check_limiters.get(check.name)
            if check.min_interval is not None
            else None
        )

        if own is None:
            return await self._query(service, check, username)

        # Take turns: a name that had this check waits until the instance's other
        # names have had it, or a cycle in step with the floor would always hand
        # the slot to the same name.
        served: set[str] = self._served.setdefault(check.name, set())
        owed: bool = any(name not in served for name in self._active)

        if (username in served and owed) or not own.try_acquire():
            logger.trace(
                f"{self.label}: skipped the {check.name} check of @{username}; "
                + (
                    "other names are due it first"
                    if username in served and owed
                    else "its rate limit has no free slot"
                )
            )

            return None

        served.add(username)

        if all(name in served for name in self._active):
            served.intersection_update({username})

        try:
            result: Availability = await check.function(service, username)
        except RateLimited as e:
            self._rate_limited(
                service,
                e,
                f"running the {check.name} check of @{username}",
                outcome="skipping that check until then",
                limiter=own,
                key=check.name,
                subject=f"{service.name}'s {check.name} check",
            )

            return None
        except Exception as e:
            logger.opt(exception=e).error(
                f"{self.label}: the {check.name} check of @{username} on "
                f"{service.name} failed"
            )

            return Availability.UNKNOWN

        self._strikes[check.name] = 0

        logger.trace(f"{self.label}: {check.name} check of @{username}: {result}")

        return result

    async def _query(
        self, service: Service[Any], check: Check, username: str
    ) -> Availability:
        """Run a check through the shared limiter, retrying after rate limits."""
        for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
            await self.limiter.acquire()

            try:
                result: Availability = await check.function(service, username)
            except RateLimited as e:
                self._rate_limited(
                    service,
                    e,
                    f"running the {check.name} check of @{username}",
                    outcome=(
                        "retrying after the pause"
                        if attempt < MAX_RATE_LIMIT_RETRIES
                        else "giving up for this cycle"
                    ),
                )

                continue
            except Exception as e:
                logger.opt(exception=e).error(
                    f"{self.label}: the {check.name} check of @{username} on "
                    f"{service.name} failed"
                )

                return Availability.UNKNOWN

            self._strikes[SHARED] = 0

            logger.trace(f"{self.label}: {check.name} check of @{username}: {result}")

            return result

        return Availability.UNKNOWN

    async def _claim(
        self, service: Service[Any], username: str, *, immediate: bool
    ) -> ClaimResult | Unconfirmed | None:
        """Claim through the shared limiter.

        An ``immediate`` claim (one a check just found available) skips the floor;
        a blind claim is paced like any query. Returns ``Unconfirmed`` when the
        claim raised and its outcome could not be settled, and None when rate
        limits outlasted every retry, so nothing was learned.
        """
        acquire: Callable[[], Awaitable[None]] = (
            self.limiter.acquire_claim if immediate else self.limiter.acquire
        )

        for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
            await acquire()

            try:
                result: ClaimResult = await service.claim(username)
            except RateLimited as e:
                self._rate_limited(
                    service,
                    e,
                    f"claiming @{username}",
                    outcome=(
                        "retrying after the pause"
                        if attempt < MAX_RATE_LIMIT_RETRIES
                        else "giving up for this cycle"
                    ),
                )

                continue
            except Exception as e:
                logger.opt(exception=e).error(
                    f"{self.label}: failed to claim @{username} on {service.name}"
                )

                return await self._settle_claim(
                    service, username, f"{type(e).__name__}: {e}"
                )

            self._strikes[SHARED] = 0

            return result

        return None

    async def _settle_claim(
        self, service: Service[Any], username: str, error: str
    ) -> ClaimResult | Unconfirmed:
        """Work out whether a claim that raised went through anyway.

        A timeout or dropped connection after the request was sent leaves the
        outcome unknown. Ask the service which name the account holds; failing that,
        re-check the name, since one that is still available was not claimed.
        Returns ``Unconfirmed`` when neither settles it.
        """
        current: str | None = await self._current_username(service)

        if current is not None:
            if current.casefold() == username.casefold():
                return ClaimResult(ClaimOutcome.CLAIMED, f"Confirmed after {error}")

            # Settled: this also answers any earlier unconfirmed claim of the name.
            self._unconfirmed.discard(username)

            return ClaimResult(ClaimOutcome.FAILED, error)

        verdict: Verdict = await self._evaluate(service, username)

        if verdict.availability is Availability.AVAILABLE:
            self._unconfirmed.discard(username)

            return ClaimResult(ClaimOutcome.FAILED, error)

        return Unconfirmed(error)

    async def _act_on_claim(
        self,
        service: Service[Any],
        username: str,
        result: ClaimResult | Unconfirmed | None,
        *,
        checked: bool,
    ) -> None:
        """Update state and notify after a claim; ``checked`` if a check preceded it."""
        if result is None:
            return

        if isinstance(result, Unconfirmed):
            first: bool = username not in self._unconfirmed

            self._unconfirmed.add(username)

            logger.warning(
                f"{self.label}: the claim of @{username} on {service.name} has an "
                f"unknown outcome ({result.detail}); lower-priority names will not be "
                "claimed until it is settled"
            )

            if first:
                await self._notify(
                    Event.CLAIM_UNCONFIRMED, service, username, detail=result.detail
                )

            return

        match result.outcome:
            case ClaimOutcome.UNAVAILABLE:
                await self._seen_unavailable(service, username, after_check=checked)
            case ClaimOutcome.FAILED:
                logger.error(
                    f"{self.label}: failed to claim @{username} on {service.name}"
                    f"{f': {result.detail}' if result.detail else ''}"
                )

                if username not in self._claim_failure_notified:
                    self._claim_failure_notified.add(username)

                    await self._notify(
                        Event.CLAIM_FAILED, service, username, detail=result.detail
                    )
            case ClaimOutcome.CLAIMED:
                replaced: str | None = self._hold(username)

                logger.success(
                    f"{self.label}: claimed @{username} on {service.name}"
                    f"{f', replacing @{replaced}' if replaced else ''}"
                )

                await self._notify(
                    Event.CLAIMED,
                    service,
                    username,
                    detail=result.detail,
                    replaced=replaced,
                )

    def _rate_limited(
        self,
        service: Service[Any],
        error: RateLimited,
        action: str,
        *,
        outcome: str,
        limiter: RateLimiter | None = None,
        key: str = SHARED,
        subject: str | None = None,
    ) -> None:
        """Pause a limiter (the service's shared one by default) and log the rate limit.

        Strikes are counted per instance and per limiter, and reset only by this
        instance's own successes through it, so another instance's healthy
        credentials cannot keep this one's backoff from growing.
        """
        self._strikes[key] = self._strikes.get(key, 0) + 1

        pause: float = (limiter or self.limiter).rate_limited(
            error.retry_after, strikes=self._strikes[key]
        )
        capped: str = (
            f" (capped from the requested {error.retry_after:.0f}s)"
            if error.retry_after is not None and error.retry_after > pause
            else ""
        )

        logger.warning(
            f"{self.label}: rate limited by {service.name} while {action}; "
            f"pausing {subject or service.name} for {pause:.1f}s{capped}, {outcome}"
        )

    async def _notify(
        self,
        event: Event,
        service: Service[Any],
        username: str,
        *,
        detail: str | None = None,
        replaced: str | None = None,
        low_confidence: bool = False,
    ) -> None:
        """Send a notification; failures are logged and never interrupt the loop."""
        try:
            await self.notifier.send(
                event,
                service,
                username,
                detail=detail,
                replaced=replaced,
                low_confidence=low_confidence,
            )
        except Exception as e:
            logger.opt(exception=e).error(
                f"{self.label}: failed to send '{event}' notification for @{username}"
            )
