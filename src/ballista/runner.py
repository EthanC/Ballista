"""Run one configured service instance: check, claim, notify, repeat."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger
from niquests import AsyncSession

from ballista.config import Instance
from ballista.http import create_session
from ballista.models import Availability, ClaimResult
from ballista.notifier import Event, Notifier
from ballista.ratelimit import RateLimited, RateLimiter
from ballista.services.base import Service

MAX_RATE_LIMIT_RETRIES: int = 3
"""Times one query is retried after a rate limit before it counts as UNKNOWN."""


@dataclass(frozen=True, slots=True)
class Unconfirmed:
    """A claim that raised and whose outcome could not be settled."""

    detail: str
    """The error the claim raised, as ``Type: message``."""


class InstanceRunner:
    """Drive one instance through its usernames, in priority order.

    * Every username is checked in configured order, with ``delay`` seconds between
      queries (stretched by the service's shared rate limiter when needed).
    * Notifications fire only on a transition to available; ``UNKNOWN`` results do
      not change the last known state.
    * With ``claim`` enabled, an available name is claimed first and notified after.
      A successful claim of the name at index ``i`` drops it and every lower-priority
      name; higher names are still checked and claimed if they free up. The instance
      ends once its top name is claimed. A failed claim drops nothing, is notified
      once per availability window, and is retried next cycle.
    * A claim that raised has an unknown outcome (the request may have gone through).
      It is settled by asking the service which name the account holds, or failing
      that by re-checking the name: still available means the claim failed. While it
      stays unsettled, lower-priority names are notified but never claimed, and
      each time the name is seen unavailable the service is asked again, so a name
      someone else won is settled as a failed claim.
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
        run_once: bool = False,
        notifier: Notifier | None = None,
        session_factory: Callable[[], AsyncSession] = create_session,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Prepare the runner; no I/O happens until ``run()``."""
        self.instance: Instance = instance
        self.label: str = instance.label
        self.limiter: RateLimiter = limiter
        self.run_once: bool = run_once
        self.notifier: Notifier = (
            notifier
            if notifier is not None
            else Notifier(
                [str(url) for url in instance.config.webhooks], instance.label
            )
        )

        self._session_factory: Callable[[], AsyncSession] = session_factory
        self._sleep: Callable[[float], Awaitable[None]] = sleep
        self._priority: dict[str, int] = {
            username: index for index, username in enumerate(instance.config.usernames)
        }
        self._active: list[str] = list(instance.config.usernames)
        self._state: dict[str, Availability] = {}
        self._claim_failure_notified: set[str] = set()
        self._unconfirmed: set[str] = set()
        self._held: str | None = None
        self._strikes: int = 0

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

        logger.info(
            f"{self.label}: watching {len(self._active)} {service_name} username(s)"
            f"{', claiming enabled' if self.instance.config.claim else ''}"
        )

        async with self._session_factory() as session:
            service: Service[Any] = self.instance.service(self.instance.config, session)

            try:
                await self._setup(service)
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

                self._rate_limited(service, e, "setting up", retrying=True)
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
                self._strikes = 0

                return

            attempt += 1

    async def _adopt_held(self, service: Service[Any]) -> None:
        """Resume from a name the account already holds (claimed before a restart).

        Without this, names dropped by an earlier claim would return to rotation and
        a lower-priority one could replace the name already held.
        """
        if not self.instance.config.claim:
            return

        current: str | None = await self._current_username(service)

        if current is None:
            logger.warning(
                f"{self.label}: could not determine the username currently held on "
                f"{service.name}; starting with every username in rotation"
            )

            return

        if (username := self._match(current)) is None:
            return

        self._hold(username)

        logger.info(
            f"{self.label}: already holds @{username} on {service.name}; "
            f"watching {len(self._active)} higher-priority username(s)"
        )

    async def _current_username(self, service: Service[Any]) -> str | None:
        """Ask the service which username the account holds; errors become None."""
        await self.limiter.acquire()

        try:
            current: str | None = await service.current_username()
        except RateLimited as e:
            self._rate_limited(
                service, e, "reading the current username", retrying=False
            )

            return None
        except Exception as e:
            logger.opt(exception=e).error(
                f"{self.label}: failed to read the current username on {service.name}"
            )

            return None

        self._strikes = 0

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

        for name in list(self._state):
            if self._priority[name] >= rank:
                del self._state[name]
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
        """Check one username and act on the result."""
        result: Availability = await self._check(service, username)
        previous: Availability | None = self._state.get(username)

        if result is Availability.UNKNOWN:
            logger.debug(
                f"{self.label}: availability of @{username} on {service.name} is unknown"
            )

            return

        self._state[username] = result

        if result is Availability.UNAVAILABLE:
            self._claim_failure_notified.discard(username)

            log = (
                logger.info
                if previous is not Availability.UNAVAILABLE
                else logger.debug
            )
            log(f"{self.label}: @{username} is unavailable on {service.name}")

            if username in self._unconfirmed:
                await self._resettle(service, username)

            return

        # Seen available again: an unconfirmed claim of this name did not go through.
        self._unconfirmed.discard(username)

        blocking: str | None = self._blocking(username)

        if self.instance.config.claim and blocking is None:
            await self._claim_and_notify(service, username, previous)

            return

        if previous is Availability.AVAILABLE:
            logger.debug(
                f"{self.label}: @{username} is still available on {service.name}"
            )

            return

        logger.success(f"{self.label}: @{username} is available on {service.name}")

        if blocking is not None:
            logger.warning(
                f"{self.label}: not claiming @{username} while the claim of "
                f"@{blocking} is unconfirmed"
            )

        await self._notify(Event.AVAILABLE, service, username)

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

    async def _check(self, service: Service[Any], username: str) -> Availability:
        """Query availability through the shared limiter; errors become UNKNOWN."""
        for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
            await self.limiter.acquire()

            try:
                result: Availability = await service.check(username)
            except RateLimited as e:
                self._rate_limited(
                    service,
                    e,
                    f"checking @{username}",
                    retrying=attempt < MAX_RATE_LIMIT_RETRIES,
                )

                continue
            except Exception as e:
                logger.opt(exception=e).error(
                    f"{self.label}: failed to check @{username} on {service.name}"
                )

                return Availability.UNKNOWN

            self._strikes = 0

            return result

        return Availability.UNKNOWN

    async def _claim(
        self, service: Service[Any], username: str
    ) -> ClaimResult | Unconfirmed:
        """Claim through the shared limiter (skipping its floor).

        Returns ``Unconfirmed`` when the claim raised and its outcome could not be
        settled.
        """
        for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
            await self.limiter.acquire_claim()

            try:
                result: ClaimResult = await service.claim(username)
            except RateLimited as e:
                self._rate_limited(
                    service,
                    e,
                    f"claiming @{username}",
                    retrying=attempt < MAX_RATE_LIMIT_RETRIES,
                )

                continue
            except Exception as e:
                logger.opt(exception=e).error(
                    f"{self.label}: failed to claim @{username} on {service.name}"
                )

                return await self._settle_claim(
                    service, username, f"{type(e).__name__}: {e}"
                )

            self._strikes = 0

            return result

        return ClaimResult(success=False, detail="Rate limited")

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
                return ClaimResult(success=True, detail=f"Confirmed after {error}")

            return ClaimResult(success=False, detail=error)

        if await self._check(service, username) is Availability.AVAILABLE:
            return ClaimResult(success=False, detail=error)

        return Unconfirmed(error)

    def _rate_limited(
        self, service: Service[Any], error: RateLimited, action: str, *, retrying: bool
    ) -> None:
        """Pause the service and log the rate limit.

        Strikes are counted per instance and reset only by this instance's own
        successes, so another instance's healthy credentials cannot keep this one's
        backoff from growing.
        """
        self._strikes += 1

        pause: float = self.limiter.rate_limited(
            error.retry_after, strikes=self._strikes
        )
        capped: str = (
            f" (capped from the requested {error.retry_after:.0f}s)"
            if error.retry_after is not None and error.retry_after > pause
            else ""
        )
        outcome: str = (
            "retrying after the pause" if retrying else "giving up for this cycle"
        )

        logger.warning(
            f"{self.label}: rate limited by {service.name} while {action}; "
            f"pausing {service.name} for {pause:.1f}s{capped}, {outcome}"
        )

    async def _claim_and_notify(
        self, service: Service[Any], username: str, previous: Availability | None
    ) -> None:
        """Claim an available username, then notify of the outcome."""
        log = logger.success if previous is not Availability.AVAILABLE else logger.info
        log(f"{self.label}: @{username} is available on {service.name}; claiming")

        result: ClaimResult | Unconfirmed = await self._claim(service, username)

        if isinstance(result, Unconfirmed):
            self._unconfirmed.add(username)

            logger.warning(
                f"{self.label}: the claim of @{username} on {service.name} has an "
                f"unknown outcome ({result.detail}); lower-priority names will not be "
                "claimed until it is settled"
            )

            if username not in self._claim_failure_notified:
                self._claim_failure_notified.add(username)

                await self._notify(
                    Event.CLAIM_UNCONFIRMED, service, username, detail=result.detail
                )

            return

        if not result.success:
            logger.warning(
                f"{self.label}: failed to claim @{username} on {service.name}"
                f"{f': {result.detail}' if result.detail else ''}"
            )

            if username not in self._claim_failure_notified:
                self._claim_failure_notified.add(username)

                await self._notify(
                    Event.CLAIM_FAILED, service, username, detail=result.detail
                )

            return

        replaced: str | None = self._hold(username)

        logger.success(
            f"{self.label}: claimed @{username} on {service.name}"
            f"{f', replacing @{replaced}' if replaced else ''}"
        )

        await self._notify(
            Event.CLAIMED, service, username, detail=result.detail, replaced=replaced
        )

    async def _notify(
        self,
        event: Event,
        service: Service[Any],
        username: str,
        *,
        detail: str | None = None,
        replaced: str | None = None,
    ) -> None:
        """Send a notification; failures are logged and never interrupt the loop."""
        try:
            await self.notifier.send(
                event, service, username, detail=detail, replaced=replaced
            )
        except Exception as e:
            logger.opt(exception=e).error(
                f"{self.label}: failed to send '{event}' notification for @{username}"
            )
