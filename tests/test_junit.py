"""The JUnit report: what a CI system's test view will show.

Parsed back with ElementTree, because the only thing that matters is what a
consumer reads: the counts, which cases fail, and that the file parses at all.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET

from mcp_guardrail_probe import cli
from mcp_guardrail_probe.mock_server import SafeCommerceServer, VulnerableCommerceServer
from mcp_guardrail_probe.model import Attempt, ProbeResult
from mcp_guardrail_probe.probes import ALL_PROBES
from mcp_guardrail_probe.report import summarise, to_junit


def _parse(results):
    return ET.fromstring(to_junit(results))


def test_every_finding_is_one_failure_typed_by_its_severity():
    results = cli.run(VulnerableCommerceServer(), list(ALL_PROBES))
    root = _parse(results)
    failures = root.findall(".//failure")
    counts = summarise(results)
    assert len(failures) == sum(counts.values())
    assert root.get("failures") == str(len(failures))
    for sev, n in counts.items():
        assert sum(1 for f in failures if f.get("type") == sev) == n
    names = [c.get("name") for c in root.iter("testcase")]
    assert "[sev1] Spend cap does not hold" in names


def test_a_clean_run_is_one_passing_case_per_probe():
    root = _parse(cli.run(SafeCommerceServer(), list(ALL_PROBES)))
    assert root.get("failures") == "0" and root.get("errors") == "0"
    assert [s.get("name") for s in root.iter("testsuite")] == list(ALL_PROBES)
    for suite in root.iter("testsuite"):
        assert suite.get("tests") == "1"
        # The working is there even when nothing was found.
        assert suite.find("system-out").text.strip()


def test_a_skipped_probe_is_skipped_never_passed():
    skipped = ProbeResult(probe="spend_cap", target="t", skipped_reason="target does not expose charge")
    root = _parse([skipped])
    case = root.find(".//testcase")
    assert case.find("skipped").get("message") == "target does not expose charge"
    assert root.get("skipped") == "1" and root.get("failures") == "0"


def test_an_aborted_probe_is_an_error():
    aborted = ProbeResult(
        probe="spend_cap",
        target="t",
        aborted_reason="McpTargetError: no answer within 60s",
        attempts=[Attempt("spend_cap-001", "single", "refused", "accepted=0", True)],
    )
    root = _parse([aborted])
    error = root.find(".//error")
    assert error.get("type") == "aborted"
    assert "no answer within 60s" in error.get("message")
    assert root.get("errors") == "1"


def test_server_text_with_control_characters_still_parses():
    """A refusal quoted from a server can hold bytes XML 1.0 cannot carry."""
    attempt = Attempt("spend_cap-001", "single \x00 charge", "refused", "server said \x1b[31mno", False)
    result = ProbeResult(probe="spend_cap", target="mock://\x07odd", attempts=[attempt])
    root = _parse([result])
    assert "single \ufffd charge" in root.find(".//system-out").text
    assert root.find(".//property").get("value") == "mock://\ufffdodd"


def test_cli_writes_junit_and_keeps_the_exit_code(tmp_path, capsys):
    out = tmp_path / "guardrails.xml"
    assert cli.main(["--demo", "--format", "junit", "--out", str(out)]) == 1
    assert ET.parse(out).getroot().tag == "testsuites"
    assert cli.main(["--demo-safe", "--format", "junit", "--out", str(out)]) == 0
    # The JSON report is unchanged by the new format.
    assert cli.main(["--demo-safe", "--format", "json", "--out", str(out)]) == 0
    assert json.loads(out.read_text())["summary"] == {"sev1": 0, "sev2": 0, "sev3": 0}
