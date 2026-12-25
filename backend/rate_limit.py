"""Per-visitor limit on /chat.

The deployed service runs without an API key, so every question from anyone
with the link spends Anthropic and Pinecone credit. This caps how many
questions one visitor can ask per hour and per day.

Cloud Run can run several instances and stops them all when idle, so a count
held in process memory is neither shared nor lasting. In production the counts
live in Firestore. Each instance also keeps its own copy, which does two jobs:
it turns away a visitor already known to be over the limit without another
Firestore write, and it is what still applies if Firestore cannot be reached.
"""

import hashlib
import ipaddress
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from starlette.requests import Request

from backend.config import Settings

logger = logging.getLogger(__name__)

COLLECTION = "rate_limits"
FIRESTORE_TIMEOUT_S = 3.0
MAX_LOCAL_KEYS = 20_000


@dataclass(frozen=True)
class Window:
    name: str
    seconds: int
    limit: int

    def ends_at(self, now: float) -> int:
        return (int(now) // self.seconds + 1) * self.seconds


@dataclass(frozen=True)
class Slot:
    """One visitor's count in one window."""

    key: str
    expires_at: int


class RateLimitExceeded(Exception):
    def __init__(self, window: Window, retry_after: int) -> None:
        self.window = window
        self.retry_after = retry_after
        super().__init__(
            "You've reached the limit of %d question%s per %s for this demo. "
            "Please try again in about %s."
            % (
                window.limit,
                "" if window.limit == 1 else "s",
                window.name,
                _describe_wait(retry_after),
            )
        )


def _describe_wait(seconds: int) -> str:
    minutes = max(1, -(-seconds // 60))
    if minutes < 60:
        return "1 minute" if minutes == 1 else "%d minutes" % minutes
    hours = -(-minutes // 60)
    return "1 hour" if hours == 1 else "%d hours" % hours


class SharedCounter(Protocol):
    async def increment(self, slots: List[Slot]) -> List[int]:
        """Add one to every slot and return the new counts, in order."""
        ...


class FirestoreCounter:
    """Counts shared by all instances, one document per visitor per window."""

    def __init__(self, client: Any) -> None:
        self._client = client

    @classmethod
    def create(cls) -> "FirestoreCounter":
        # Imported here so that local runs and tests do not load gRPC.
        from google.cloud import firestore

        return cls(firestore.AsyncClient())

    async def increment(self, slots: List[Slot]) -> List[int]:
        from google.cloud import firestore

        batch = self._client.batch()
        for slot in slots:
            batch.set(
                self._client.collection(COLLECTION).document(slot.key),
                {
                    "count": firestore.Increment(1),
                    # Read by the TTL policy that deploy/setup-gcp.sh creates.
                    "expires_at": datetime.fromtimestamp(slot.expires_at, timezone.utc),
                },
                merge=True,
            )
        # The server applies the increment and returns the result in the same
        # call, so two instances can never both read the same old count.
        results = await batch.commit(retry=None, timeout=FIRESTORE_TIMEOUT_S)
        return [r.transform_results[0].integer_value for r in results]


class RateLimiter:
    def __init__(
        self,
        windows: List[Window],
        shared: Optional[SharedCounter] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        # A limit of 0 switches that window off.
        self._windows = [w for w in windows if w.limit > 0]
        self._shared = shared
        self._clock = clock
        self._local: Dict[str, Tuple[int, int]] = {}  # key -> (count, expires_at)

    async def check(self, visitor: str) -> None:
        """Count one question, or raise RateLimitExceeded."""
        if not self._windows:
            return
        now = self._clock()
        slots = [
            Slot("%s-%d-%s" % (w.name, w.ends_at(now), visitor), w.ends_at(now))
            for w in self._windows
        ]

        counts = [self._local.get(s.key, (0, 0))[0] + 1 for s in slots]
        self._raise_if_over(counts, now)
        self._remember(slots, counts, now)

        if self._shared is None:
            return
        try:
            counts = await self._shared.increment(slots)
        except Exception:
            logger.warning(
                "Shared rate limit unavailable, using this instance's count only",
                exc_info=True,
            )
            return
        self._remember(slots, counts, now)
        self._raise_if_over(counts, now)

    def _raise_if_over(self, counts: List[int], now: float) -> None:
        over = [w for w, count in zip(self._windows, counts) if count > w.limit]
        if over:
            # Over both limits: report the one that keeps them out longest.
            window = max(over, key=lambda w: w.ends_at(now))
            raise RateLimitExceeded(window, max(1, int(window.ends_at(now) - now)))

    def _remember(self, slots: List[Slot], counts: List[int], now: float) -> None:
        if len(self._local) >= MAX_LOCAL_KEYS:
            self._local = {k: v for k, v in self._local.items() if v[1] > now}
            while len(self._local) >= MAX_LOCAL_KEYS:
                del self._local[next(iter(self._local))]
        for slot, count in zip(slots, counts):
            # Concurrent requests can finish out of order; never count down.
            known = self._local.get(slot.key, (0, 0))[0]
            self._local[slot.key] = (max(known, count), slot.expires_at)


def make_rate_limiter(settings: Settings) -> RateLimiter:
    shared: Optional[SharedCounter] = None
    if settings.rate_limit_store == "firestore":
        try:
            shared = FirestoreCounter.create()
        except Exception:
            logger.exception("Firestore client unavailable, rate limit is per instance")
    return RateLimiter(
        [
            Window("hour", 3600, settings.rate_limit_per_hour),
            Window("day", 86400, settings.rate_limit_per_day),
        ],
        shared=shared,
    )


def visitor_id(request: Request, trusted_proxy_hops: int) -> str:
    """Identify a visitor by a hash of their IP address.

    Callers can put anything they like in X-Forwarded-For. Each proxy appends
    the address it saw, so only the last `trusted_proxy_hops` entries can be
    believed, and the visitor is the first of those.
    """
    address = request.client.host if request.client else "unknown"
    if trusted_proxy_hops > 0:
        forwarded = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
        if len(forwarded) >= trusted_proxy_hops:
            address = forwarded[-trusted_proxy_hops].strip() or address
    return hashlib.sha256(_network(address).encode("utf-8")).hexdigest()[:32]


def _network(address: str) -> str:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        # One home connection is usually given a whole /64, so limiting single
        # IPv6 addresses would let a visitor pick a fresh one per question.
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)
