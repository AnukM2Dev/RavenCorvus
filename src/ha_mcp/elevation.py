"""Override and Escalation.

Restricted writes (locks, the alarm, cameras off, PANIC edits, host reboot) need one of two
grants, each unlocked by an incantation that ends with a secret word only the operator knows:

- Override ("One feather <secret>") opens ONE named function, e.g. ``lock.front_door`` or
  ``automation/panic1``, for a few minutes.
- Escalation ("From the World-Ash I call the unkindness: rise, and see all. <secret>") opens
  every restricted function for a set time.
- "Corvus dormit" ends every grant at once and needs no secret.

The opener alone grants nothing; the secret is checked here, server-side, in constant time.
Wrong attempts are counted and lock both tiers out for a while once the limit is reached.
State lives in this process only, so a restart of the add-on ends every grant.
"""

from __future__ import annotations

import hmac
import re
import time
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Callable, Iterable

from .config import Settings

_NON_WORD = re.compile(r"[^a-z0-9]+")


def normalize(text: str) -> str:
    """Lowercase, punctuation and spacing folded, so 'World-Ash' == 'world ash'."""
    return _NON_WORD.sub(" ", text.lower()).strip()


class ElevationError(PermissionError):
    """An incantation was refused. The message never says which part was wrong."""


@dataclass
class Grant:
    scope: str  # "*" for escalation, otherwise a glob such as "lock.front_door"
    until: float


def normalize_target(target: str) -> str:
    """'lock' -> 'lock.*'; 'Lock.Front_Door' -> 'lock.front_door'; config ids keep their '/'."""
    t = target.strip().lower()
    if t and "." not in t and "/" not in t and "*" not in t:
        return f"{t}.*"
    return t


class Elevation:
    def __init__(self, settings: Settings, clock: Callable[[], float] = time.monotonic) -> None:
        self.s = settings
        self.clock = clock
        self.escalation: Grant | None = None
        self.overrides: list[Grant] = []
        self._failures: list[float] = []
        self._locked_until = 0.0
        # Bumped on every change so a scheduled "expired" announcement can tell whether it
        # still belongs to the grant it was scheduled for.
        self.generation = 0

    # ------------------------------------------------------------------ state
    def _prune(self) -> None:
        now = self.clock()
        if self.escalation and self.escalation.until <= now:
            self.escalation = None
        self.overrides = [g for g in self.overrides if g.until > now]

    @property
    def escalated(self) -> bool:
        self._prune()
        return self.escalation is not None

    def available(self) -> dict[str, bool]:
        return {
            "escalation": bool(self.s.escalation_secret),
            "override": bool(self.s.override_secret),
        }

    def status(self) -> dict:
        self._prune()
        now = self.clock()
        out: dict = {
            "escalated": self.escalation is not None,
            "overrides": [
                {"scope": g.scope, "seconds_left": int(g.until - now)} for g in self.overrides
            ],
            "tiers_configured": self.available(),
        }
        if self.escalation:
            out["escalation_seconds_left"] = int(self.escalation.until - now)
        if self._locked_until > now:
            out["locked_out_seconds"] = int(self._locked_until - now)
        return out

    def permits(self, scopes: Iterable[str]) -> list[str]:
        """Return the scopes NOT covered by a current grant (empty = permitted)."""
        self._prune()
        scopes = [s.lower() for s in scopes]
        if self.escalation:
            return []
        return [s for s in scopes if not any(fnmatchcase(s, g.scope) for g in self.overrides)]

    # ------------------------------------------------------------------ incantations
    def _matches(self, spoken: str, openers: Iterable[str]) -> str | None:
        """If ``spoken`` starts with one of the openers, return what follows it."""
        for opener in sorted((normalize(o) for o in openers), key=len, reverse=True):
            if opener and (spoken == opener or spoken.startswith(opener + " ")):
                return spoken[len(opener):].strip()
        return None

    def _secret_ok(self, attempt: str, secret: str) -> bool:
        if not secret:
            return False
        return hmac.compare_digest(attempt.encode(), normalize(secret).encode())

    def _fail(self, message: str) -> ElevationError:
        now = self.clock()
        window = self.s.lockout_minutes * 60
        self._failures = [t for t in self._failures if now - t < window] + [now]
        if len(self._failures) >= self.s.max_failed_incantations:
            self._locked_until = now + window
            self._failures = []
            return ElevationError(
                "The ravens do not answer. Too many failed incantations: Override and Escalation "
                f"are sealed for {int(self.s.lockout_minutes)} minutes."
            )
        return ElevationError(message)

    def invoke(self, incantation: str, target: str | None = None) -> dict:
        spoken = normalize(incantation)
        now = self.clock()

        if self._matches(spoken, self.s.stand_down_phrases) is not None:
            had = self.escalation is not None or bool(self.overrides)
            self.escalation = None
            self.overrides = []
            self.generation += 1
            return {"tier": "stand_down", "ended": had}

        if self._locked_until > now:
            raise ElevationError(
                "The ravens do not answer. Override and Escalation are sealed for another "
                f"{int(self._locked_until - now)} seconds after repeated failed incantations."
            )

        rest = self._matches(spoken, self.s.escalation_openers)
        if rest is not None:
            if not self.s.escalation_secret:
                raise ElevationError(
                    "Escalation is not configured: set escalation_secret in the add-on options."
                )
            if not self._secret_ok(rest, self.s.escalation_secret):
                raise self._fail("The incantation is not complete. Escalation refused.")
            self._failures = []
            minutes = self.s.escalation_minutes
            self.escalation = Grant("*", now + minutes * 60)
            self.generation += 1
            return {"tier": "escalation", "minutes": minutes, "generation": self.generation}

        rest = self._matches(spoken, self.s.override_openers)
        if rest is not None:
            if not self.s.override_secret:
                raise ElevationError(
                    "Override is not configured: set override_secret in the add-on options."
                )
            if not self._secret_ok(rest, self.s.override_secret):
                raise self._fail("The incantation is not complete. Override refused.")
            if not target or not target.strip():
                raise ElevationError(
                    "An Override opens one function. Name it as `target`, e.g. 'lock.front_door', "
                    "'automation/<id>' or 'hassio.host_reboot'."
                )
            scope = normalize_target(target)
            if scope in ("*", "*.*"):
                raise ElevationError("An Override is for one function. Use Escalation for everything.")
            self._failures = []
            minutes = self.s.override_minutes
            self.overrides = [g for g in self.overrides if g.scope != scope]
            self.overrides.append(Grant(scope, now + minutes * 60))
            self.generation += 1
            return {"tier": "override", "scope": scope, "minutes": minutes}

        # Not an incantation at all: do not count it as a guess.
        raise ElevationError(
            "That is not an incantation Raven knows. Pass exactly what the user said, opener and "
            "secret word together."
        )
