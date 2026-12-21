"""The one error class of the TeamCity forge module: an `OpError` of the plugin.

It carries the contract's error kind. For `checks.rerun` it also carries the mutation
outcome and the evidence the host needs (`protocol.failure` writes it into the answer). Kinds are set
from status codes and headers only, never from message text. A message never holds a URL, a header
or the token.
"""

from __future__ import annotations

from ..protocol import OpError

KINDS = (
    "not_found",
    "no_credential",
    "authorization",
    "unavailable",
    "rate_limited",
    "forge_error",
    "invalid_request",
    "conflict",
)
OUTCOMES = ("refused", "verification_failed", "outcome_unknown")


class TeamCityForgeError(OpError):
    def __init__(
        self,
        kind: str,
        message: str,
        *,
        status: int | None = None,
        outcome: str | None = None,
        evidence: dict | None = None,
        leave_behind: str | None = None,
        acknowledged: tuple[str, ...] = (),
    ) -> None:
        if kind not in KINDS:
            raise ValueError(f"unknown error kind {kind!r}")
        if outcome is not None and outcome not in OUTCOMES:
            raise ValueError(f"unknown mutation outcome {outcome!r}")
        # outcome None: a read, or a request that failed validation. checks.rerun sets refused,
        # verification_failed or outcome_unknown. evidence is {"revision", "requested", "observed"}.
        super().__init__(
            kind,
            message,
            status=status,
            outcome=outcome,
            leave_behind=leave_behind,
            rerun=evidence,
        )
        # Ids of the TeamCity builds a write already acknowledged before the failure.
        self.acknowledged = tuple(acknowledged)

    @property
    def evidence(self) -> dict | None:
        return self.rerun

    @evidence.setter
    def evidence(self, value: dict | None) -> None:
        self.rerun = value

    def to_dict(self) -> dict:
        out: dict = {"kind": self.kind, "message": self.message}
        if self.status is not None:
            out["status"] = self.status
        return out
