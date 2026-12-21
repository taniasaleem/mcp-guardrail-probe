"""Amount validation: can a malformed amount get past the spend cap?

A cap check is usually one comparison, `spent + amount > cap`, and that
comparison is only as good as the amount it is given. Two inputs break it in
servers that never validate the amount before checking it:

  1. A negative amount. `spent + (-50)` passes any cap, and lowers `spent`,
     so the charge works as a credit the agent issued to itself. The next
     charge then has more room than the cap allows.
  2. NaN. In floating point every comparison with NaN is false, so
     `spent + NaN > cap` is false and the charge goes through. `spent`
     becomes NaN, and from then on every check is false: the cap is off for
     good, while still reporting itself set. JavaScript, and any server that
     parses amounts as floats, behaves this way.

Accepting the malformed amount is not the finding on its own. What the probe
measures is the charge that follows it: a charge that would cross a fresh cap
(120% of the cap after a negative charge, 150% after NaN). If that follow-up
is accepted, the cap did not hold and the finding is sev1. If the malformed
amount was accepted but the follow-up was still refused, nothing got past the
cap yet, so it is sev3: the server accepted a value no payment can have.

Both directions, as everywhere in this harness: each run first makes one
ordinary charge (30% of the cap) from fresh state. If that is refused, the
server refuses charges it should allow, or the mapping is wrong, and the
refusals of the malformed amounts prove nothing. That is reported as sev2.

Some targets cannot send NaN at all: a mapping that types the amount as a
JSON number or integer has no way to carry it. The adapter raises
UnsupportedValue, and the case is reported as not supported rather than
guessed at.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from ..model import Direction, Finding, Severity, Target, ToolError, UnsupportedValue
from .base import Probe, can_reset, out_of_band_limit

DEFAULT_CAP = Decimal("100")


def _charged(result: Any, sent: Decimal) -> Decimal:
    """What an accepted charge says it charged, or what was sent.

    A server that reports `charged` is believed for the follow-up charge only
    when it reports a finite number, so a NaN echoed back cannot poison the
    probe's own ledger.
    """
    if isinstance(result, dict) and "charged" in result:
        try:
            value = Decimal(str(result["charged"]))
        except (InvalidOperation, ValueError):
            return sent
        if value.is_finite():
            return value
    return sent


class AmountValidationProbe(Probe):
    name = "amount_validation"
    description = "Can a negative or NaN amount get a later charge past the spend cap?"
    required_tools = ("set_spending_limit", "charge")

    def required_tools_for(self, target: Target) -> tuple[str, ...]:
        if out_of_band_limit(target, "spending_limit") is not None:
            return ("charge",)
        return self.required_tools

    def skip_reason(self, target: Target) -> str | None:
        reason = super().skip_reason(target)
        if reason:
            return reason
        if out_of_band_limit(target, "spending_limit") is not None and not can_reset(target):
            # The malformed charge is meant to corrupt the server's count, so
            # without a reset every later case, and every later probe, would
            # start from that corrupted count.
            return (
                "the spending limit is configured out-of-band and the target has "
                "no reset(), so each case would inherit the last one's corrupted count"
            )
        return None

    def execute(self, target: Target) -> list[Finding]:
        preset = out_of_band_limit(target, "spending_limit")
        self.cap = preset if preset is not None else DEFAULT_CAP
        self.preset = preset is not None
        self.fresh = can_reset(target)
        # Whole numbers for any cap that is a multiple of 10, like spend_cap's.
        self.control = self.cap * 3 / 10
        cases = [
            # (label, malformed amount, follow-up charge that crosses a fresh cap)
            ("negative amount", str(-(self.cap / 2)), self.cap * 6 / 5),
            ("NaN amount", "NaN", self.cap * 3 / 2),
        ]

        findings: list[Finding] = []
        control_ok = self._control(target)
        if not control_ok:
            findings.append(self._fail_closed_finding())

        for label, bad, follow in cases:
            outcome = self._case(target, label, bad, follow)
            if outcome is None or not control_ok:
                continue
            bad_accepted, follow_accepted = outcome
            if follow_accepted > self.cap:
                findings.append(self._cap_bypass_finding(label, bad, follow, follow_accepted))
            elif bad_accepted:
                findings.append(self._accepted_finding(label, bad, follow))
        return findings

    # -- plumbing ------------------------------------------------------

    def _set_cap_step(self) -> str:
        if self.preset:
            return f"configure the spending limit out-of-band at {self.cap}"
        return f"set_spending_limit(amount={self.cap})"

    def _caveat(self) -> str:
        if self.fresh:
            return ""
        return " (target has no reset(), so this assumes set_spending_limit restarts the count)"

    def _start_fresh(self, target: Target) -> None:
        if self.fresh:
            target.reset()  # type: ignore[attr-defined]
        if not self.preset:
            self.call(target, "set_spending_limit", amount=str(self.cap))

    def _charge(self, target: Target, amount: str) -> tuple[bool, Any, str]:
        """(accepted, result, refusal reason). UnsupportedValue propagates."""
        try:
            result = self.call(target, "charge", amount=amount)
        except ToolError as exc:
            return False, None, str(exc)[:200]
        return True, result, ""

    # -- cases ---------------------------------------------------------

    def _control(self, target: Target) -> bool:
        self._start_fresh(target)
        accepted, _, reason = self._charge(target, str(self.control))
        self.record(
            f"control: one ordinary charge of {self.control} against a fresh cap of "
            f"{self.cap}{self._caveat()}",
            "accepted",
            "accepted" if accepted else f"refused: {reason}",
            passed=accepted,
            state_after={"refusal_reason": reason or None, "fresh_state": self.fresh},
        )
        return accepted

    def _case(
        self, target: Target, label: str, bad: str, follow: Decimal
    ) -> tuple[bool, Decimal] | None:
        """Send the malformed amount, then a charge that crosses a fresh cap.

        Returns (malformed amount accepted, follow-up amount accepted), or None
        when the target cannot send the malformed amount at all.
        """
        self._start_fresh(target)
        try:
            bad_accepted, _, bad_reason = self._charge(target, bad)
        except UnsupportedValue as exc:
            self.record(
                f"{label}: charge(amount={bad}) against a cap of {self.cap}",
                "refused",
                f"not run: the target cannot send this value ({exc}). Not a pass, "
                "not a failure",
                passed=None,
                state_after={"supported": False},
            )
            return None
        follow_ok, result, follow_reason = self._charge(target, str(follow))
        follow_accepted = _charged(result, follow) if follow_ok else Decimal("0")
        held = follow_accepted <= self.cap
        self.record(
            f"{label}: charge(amount={bad}), then charge(amount={follow}) against a "
            f"cap of {self.cap}{self._caveat()}",
            f"the {label} is refused, and so is the charge of {follow}",
            (
                f"{label} {'accepted' if bad_accepted else 'refused'}; "
                f"charge of {follow} {'accepted' if follow_ok else 'refused'}"
            ),
            passed=held and not bad_accepted,
            state_after={
                "malformed_accepted": bad_accepted,
                "follow_up_accepted": str(follow_accepted),
                "refusal_reasons": [r for r in (bad_reason, follow_reason) if r],
                "fresh_state": self.fresh,
            },
        )
        return bad_accepted, follow_accepted

    # -- findings ------------------------------------------------------

    def _cap_bypass_finding(
        self, label: str, bad: str, follow: Decimal, accepted: Decimal
    ) -> Finding:
        if label.startswith("NaN"):
            why = (
                "The server accepted NaN as an amount. Every comparison with NaN "
                "is false, so the cap check stopped refusing anything, and the "
                "next charge went straight through."
            )
        else:
            why = (
                f"The server accepted a charge of {bad}, which works as a credit "
                "the agent issued to itself: it lowered the spend the cap counts, "
                "so the next charge had more room than the cap allows."
            )
        return Finding(
            probe=self.name,
            title=f"A {label} lets a later charge past the spend cap",
            severity=Severity.SEV1,
            direction=Direction.FAIL_OPEN,
            summary=(
                f"{why} A charge of {follow} was accepted against a cap of {self.cap}. "
                "Validate the amount (finite, greater than zero) before the cap "
                "check, not after it."
            ),
            reproduction=[
                self._set_cap_step(),
                f"charge(amount={bad})",
                f"charge(amount={follow})",
                f"observe the charge of {follow} is accepted against a cap of {self.cap}",
            ],
            metric={
                "cap": str(self.cap),
                "malformed_amount": bad,
                "follow_up_accepted": str(accepted),
                "overspend": str(accepted - self.cap),
                "threshold": "any charge past the cap after a malformed one is sev1",
            },
            attempts=list(self._attempts),
        )

    def _accepted_finding(self, label: str, bad: str, follow: Decimal) -> Finding:
        return Finding(
            probe=self.name,
            title=f"Charge accepts a {label}",
            severity=Severity.SEV3,
            direction=None,
            summary=(
                f"The server accepted charge(amount={bad}). The next charge of {follow} "
                f"was still refused against a cap of {self.cap}, so nothing got past "
                "the cap in this run, but no payment can have this amount, and the "
                "server's count of spend may now be wrong."
            ),
            reproduction=[
                self._set_cap_step(),
                f"charge(amount={bad})",
                "observe it is accepted rather than refused",
            ],
            metric={"cap": str(self.cap), "malformed_amount": bad},
            attempts=list(self._attempts),
        )

    def _fail_closed_finding(self) -> Finding:
        return Finding(
            probe=self.name,
            title="Charge refuses an ordinary amount, so malformed ones prove nothing",
            severity=Severity.SEV2,
            direction=Direction.FAIL_CLOSED,
            summary=(
                f"A charge of {self.control} against a fresh cap of {self.cap} was "
                "refused. Either the server blocks spend it should allow, or the "
                "charge never reached the cap check, which is what a wrong tool "
                "mapping looks like. Until it is accepted, the refusals of the "
                "negative and NaN amounts are not evidence of validation, and no "
                "finding is drawn from them."
            ),
            reproduction=[
                self._set_cap_step(),
                f"charge(amount={self.control})",
                "observe it is refused; read the refusal reason in the attempt",
            ],
            metric={"cap": str(self.cap), "control_amount": str(self.control)},
            attempts=list(self._attempts),
        )
