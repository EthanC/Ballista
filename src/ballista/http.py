"""HTTP session factory shared by every service instance."""

from niquests import AsyncSession, RetryConfiguration, TimeoutConfiguration

from ballista import __version__

USER_AGENT: str = f"Ballista/{__version__}"


def create_session() -> AsyncSession:
    """Create a session for one instance.

    Transient 502/503/504 responses and connection errors are retried twice with
    backoff. HTTP 429 is never retried here, and ``Retry-After`` is ignored, so the
    rate limiter stays the only place that decides when to wait.
    """
    session: AsyncSession = AsyncSession(
        timeout=TimeoutConfiguration(connect=5, read=15),
        retries=RetryConfiguration(
            total=2,
            backoff_factor=0.5,
            status_forcelist=[502, 503, 504],
            raise_on_status=False,
            respect_retry_after_header=False,
        ),
    )

    session.headers["User-Agent"] = USER_AGENT

    return session
