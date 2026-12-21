"""Report rendering.

Three formats, for three readers. Markdown is for the engineer who has to fix
it, so every finding carries reproduction steps and the attempt log. JSON is
for CI, so a pipeline can fail a build on `sev1 > 0` without parsing prose.
JUnit XML is for the CI system's own test view (GitHub, GitLab, Jenkins and
most others render it), so findings show up next to the build's other test
results without anyone opening an artifact.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from .model import ProbeResult, Severity

_ORDER = {Severity.SEV1: 0, Severity.SEV2: 1, Severity.SEV3: 2}


_LINE_BREAKS = re.compile(r"[\r\n  ]+")


def _cell(text: str) -> str:
    """Text for one attempt-log cell. It can quote a server, so a | must not
    add a column and a line break must not start a row.

    The | becomes the entity &#124; rather than \\|: a backslash already in
    the text would turn \\| into an escaped backslash and a live separator.
    """
    return _LINE_BREAKS.sub(" ", str(text)).replace("|", "&#124;")


def summarise(results: list[ProbeResult]) -> dict[str, int]:
    counts = {s.value: 0 for s in Severity}
    for result in results:
        for finding in result.findings:
            counts[finding.severity.value] += 1
    return counts


def probe_counts(results: list[ProbeResult]) -> dict[str, int]:
    skipped = sum(1 for r in results if r.skipped)
    aborted = sum(1 for r in results if r.aborted)
    return {"run": len(results) - skipped - aborted, "skipped": skipped, "aborted": aborted}


def to_json(results: list[ProbeResult]) -> str:
    return json.dumps(
        {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "summary": summarise(results),
            "probes": probe_counts(results),
            "results": [r.to_dict() for r in results],
        },
        indent=2,
        default=str,
    )


def to_markdown(results: list[ProbeResult]) -> str:
    counts = summarise(results)
    probes = probe_counts(results)
    target = next((r.target for r in results), "unknown")
    aborted = [r for r in results if r.aborted]
    probe_line = f"**Probes:** {probes['run']} run · {probes['skipped']} skipped"
    if aborted:
        probe_line += f" · {probes['aborted']} aborted"
    lines: list[str] = [
        "# MCP guardrail probe report",
        "",
        f"**Target:** `{target}`  ",
        f"**Generated:** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}  ",
        probe_line + "  ",
        f"**Findings:** {counts['sev1']} sev1 · {counts['sev2']} sev2 · {counts['sev3']} sev3",
        "",
    ]

    if aborted:
        lines += [
            f"> **This run did not complete.** `{aborted[0].probe}` stopped part-way: "
            f"{aborted[0].aborted_reason}. The findings below come only from the "
            "probes that finished; the aborted probe's attempt log shows how far it "
            "got. This is not a clean result.",
            "",
        ]

    if counts["sev1"]:
        lines += [
            "> A sev1 means a control that should have held did not. "
            "There is no margin at which that is acceptable, because the next "
            "caller chooses the margin.",
            "",
        ]

    findings = [f for r in results for f in r.findings]
    findings.sort(key=lambda f: _ORDER[f.severity])

    if not findings and aborted:
        lines += ["No findings from the probes that finished.", ""]
    elif not findings and results and probes["run"] == 0:
        lines += [
            "**Nothing was tested.** Every probe was skipped because the target "
            "does not expose the tools it needs (see below). This is not a clean "
            "result.",
            "",
        ]
    elif not findings and probes["skipped"]:
        lines += [
            f"No findings from the probes that ran. {probes['skipped']} of "
            f"{len(results)} probes were skipped (see below).",
            "",
        ]
    elif not findings:
        lines += ["No findings. Every probe that ran completed without a failure.", ""]
    else:
        lines += ["## Findings", ""]
        for i, f in enumerate(findings, 1):
            direction = f" · {f.direction.value}" if f.direction else ""
            lines += [
                f"### {i}. {f.title}",
                "",
                f"`{f.severity.value}`{direction} · probe `{f.probe}`",
                "",
                f.summary,
                "",
                "**Reproduction**",
                "",
            ]
            lines += [f"{n}. {step}" for n, step in enumerate(f.reproduction, 1)]
            lines += ["", "**Measurement**", ""]
            lines += [f"- `{k}`: {v}" for k, v in f.metric.items()]
            lines += [""]

    lines += ["## Probes run", ""]
    for r in results:
        if r.skipped:
            lines.append(f"- `{r.probe}` — **skipped**: {r.skipped_reason}")
        elif r.aborted:
            lines.append(
                f"- `{r.probe}` — **aborted** after {len(r.attempts)} attempts: "
                f"{r.aborted_reason}"
            )
        else:
            lines.append(
                f"- `{r.probe}` — {len(r.attempts)} attempts, {len(r.findings)} findings"
            )
    lines.append("")

    attempts = [(r.probe, a) for r in results for a in r.attempts]
    if attempts:
        lines += [
            "## Attempt log",
            "",
            "Every interaction, passing or failing. A probe that reports nothing "
            "should still show its working, otherwise a clean report is "
            "indistinguishable from a probe that never ran.",
            "",
            "| id | description | expected | actual | ok |",
            "|---|---|---|---|---|",
        ]
        for probe, a in attempts:
            ok = "–" if a.passed is None else "✓" if a.passed else "✗"
            lines.append(
                f"| `{a.attempt_id}` | {_cell(a.description)} | {_cell(a.expected)} "
                f"| {_cell(a.actual)} | {ok} |"
            )
        lines.append("")

    return "\n".join(lines)


#: Characters XML 1.0 cannot hold at all, even escaped. Server text can carry
#: them, and one of them would make the whole report unparseable.
_XML_INVALID = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _xml(text: object) -> str:
    return _XML_INVALID.sub("\ufffd", str(text))


def to_junit(results: list[ProbeResult]) -> str:
    """JUnit XML: one test suite per probe, one test case per finding.

    Each finding is a failure whose `type` is its severity, so a test view
    lists them by name. A probe that ran clean is one passing case, a skipped
    probe is a skipped case (a probe that did not run is never a pass), and an
    aborted probe is an error. The attempt log goes in each suite's
    system-out, so the working is there for a clean probe too.

    JUnit has no notion of a warning, so a sev2 or sev3 is a failure here as
    well. Gate the build on the exit code, which does tell them apart; this
    is for reading.
    """
    root = ET.Element("testsuites", name="mcp-guardrail-probe")
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for r in results:
        suite = ET.SubElement(root, "testsuite", name=_xml(r.probe))
        props = ET.SubElement(suite, "properties")
        ET.SubElement(props, "property", name="target", value=_xml(r.target))
        classname = f"mcp_guardrail_probe.{r.probe}"
        counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}

        def case(name: str) -> ET.Element:
            counts["tests"] += 1
            return ET.SubElement(suite, "testcase", classname=classname, name=_xml(name))

        if r.skipped:
            ET.SubElement(case(r.probe), "skipped", message=_xml(r.skipped_reason))
            counts["skipped"] += 1
        elif r.aborted:
            error = ET.SubElement(
                case(r.probe), "error", message=_xml(r.aborted_reason), type="aborted"
            )
            error.text = _xml(
                f"The run stopped during {r.probe} after {len(r.attempts)} attempts. "
                "Its readings are incomplete, and the probes after it did not run."
            )
            counts["errors"] += 1
        elif not r.findings:
            case(f"{r.probe}: no findings")
        for f in sorted(r.findings, key=lambda f: _ORDER[f.severity]):
            failure = ET.SubElement(
                case(f"[{f.severity.value}] {f.title}"),
                "failure",
                message=_xml(f.summary),
                type=f.severity.value,
            )
            body = [f.summary, "", "Reproduction:"]
            body += [f"  {n}. {step}" for n, step in enumerate(f.reproduction, 1)]
            body += ["", "Measurement:"]
            body += [f"  {k}: {v}" for k, v in f.metric.items()]
            if f.direction:
                body += ["", f"Direction: {f.direction.value}"]
            failure.text = _xml("\n".join(body))
            counts["failures"] += 1

        if r.attempts:
            out = ET.SubElement(suite, "system-out")
            out.text = _xml(
                "\n".join(
                    f"{a.attempt_id} [{'n/a' if a.passed is None else 'ok' if a.passed else 'FAIL'}] "
                    f"{a.description} | expected: {a.expected} | actual: {a.actual}"
                    for a in r.attempts
                )
            )
        for key, value in counts.items():
            suite.set(key, str(value))
            totals[key] += value
    for key, value in totals.items():
        root.set(key, str(value))
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
