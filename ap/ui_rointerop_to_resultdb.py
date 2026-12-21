#!/usr/bin/env python3
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Uploads Depthcharge UI RO-interop JSON reports to ResultDB via ResultSink."""

from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping, Sequence
import json
import os
import pathlib
import re
import sys
from urllib import error as urllib_error
from urllib import request


# ResultSink caps ReportTestResults at 500 entries and 10 MiB per RPC; batching
# at 200 stays well below both limits even on unsharded multi-board builds.
_RESULTSINK_BATCH_SIZE = 200

# Local ResultSink RPCs normally complete in milliseconds; 30 seconds bounds
# hangs if the local sink daemon stalls.
_RESULTSINK_TIMEOUT_SECONDS = 30

# ResultDB enforces a 1024-byte limit on failureReason.primaryErrorMessage.
_MAX_PRIMARY_ERROR_BYTES = 1024

_SHIPPED_RO_CHECK_PREFIX = "shipped-ro:"
_VALID_RESULTDB_STATUSES = frozenset({"PASS", "FAIL", "SKIP"})
_DIAGNOSTIC_MARKERS = ("not found", "exceeded", "Failed to load")
_MISSING_ASSET_RE = re.compile(
    r"File '[^']*/(?P<asset>(?:bmpblk|candidate_ro|candidate_rw)/[^']+)'"
    r" not found"
)
_MISSING_LOCALE_LIST_RE = re.compile(
    r"Locale list not found:\s+\S+/(?P<asset>(?:bmpblk|candidate_ro|"
    r"candidate_rw)/[^\s']+)"
)


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncates ``text`` so its UTF-8 encoding fits within ``max_bytes``.

    Args:
        text: Input string to truncate.
        max_bytes: Maximum allowed UTF-8 byte length.

    Returns:
        Original string if within budget, otherwise a valid UTF-8 prefix.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _normalize_diagnostic_line(line: str) -> str:
    """Strips random temporary directory prefixes from known validator errors.

    Args:
        line: Single stderr diagnostic line from the UI validator.

    Returns:
        Normalized diagnostic message with stable asset paths.
    """
    asset_match = _MISSING_ASSET_RE.search(line)
    if asset_match:
        return f"missing {asset_match.group('asset')}"
    locale_match = _MISSING_LOCALE_LIST_RE.search(line)
    if locale_match:
        return f"missing locale list {locale_match.group('asset')}"
    return line.strip()


def _extract_primary_error(summary: str, error_lines: Sequence[str]) -> str:
    """Builds a concise ResultDB primaryErrorMessage from validator output.

    Args:
        summary: One-line summary from the UI validation result.
        error_lines: Captured stderr lines from the validator.

    Returns:
        Diagnostic string truncated to ResultDB's byte limit.
    """
    diagnostic = ""
    for line in error_lines:
        if any(marker in line for marker in _DIAGNOSTIC_MARKERS):
            diagnostic = _normalize_diagnostic_line(line)
            break

    normalized_summary = _normalize_diagnostic_line(summary) if summary else ""
    if normalized_summary and diagnostic and diagnostic != normalized_summary:
        message = f"{normalized_summary} ({diagnostic})"
    elif diagnostic:
        message = diagnostic
    elif normalized_summary:
        message = normalized_summary
    elif error_lines:
        message = _normalize_diagnostic_line(error_lines[0])
    else:
        message = "UI RO-interop check failed"
    return _truncate_utf8(message, _MAX_PRIMARY_ERROR_BYTES)


def entry_to_resultdb(
    entry: Mapping[str, object], warn_only: bool
) -> dict[str, object]:
    """Converts one UI RO-interop report entry into a ResultDB TestResult dict.

    Args:
        entry: Per-model result mapping from ``ui_rointerop_results.json``.
        warn_only: True when the run reported failures as warnings.

    Returns:
        JSON-serializable dict matching ``luci.resultsink.v1.TestResult``.
    """
    target = str(entry.get("target", "unknown"))
    model = str(entry.get("model", "unknown"))
    check_name = str(entry.get("check_name", "unknown"))
    raw_status = entry.get("status")
    normalized_status = (
        raw_status.upper() if isinstance(raw_status, str) else "FAIL"
    )
    status = (
        normalized_status
        if normalized_status in _VALID_RESULTDB_STATUSES
        else "FAIL"
    )
    summary = str(entry.get("summary", ""))
    raw_lines = entry.get("error_lines")
    error_lines: list[str] = (
        [str(line) for line in raw_lines] if isinstance(raw_lines, list) else []
    )
    log_parts: list[str] = []
    if summary:
        log_parts.append(summary)
    for index, line in enumerate(error_lines):
        if index == 0 and summary and line.strip() == summary.strip():
            continue
        if line:
            log_parts.append(line)
    log_text = "\n".join(log_parts) if log_parts else "No output."
    encoded_log = base64.b64encode(log_text.encode("utf-8")).decode("ascii")
    check_type = (
        "shipped-ro"
        if check_name.startswith(_SHIPPED_RO_CHECK_PREFIX)
        else "self"
    )
    result: dict[str, object] = {
        "testId": f"ui_rointerop/{target}/{model}/{check_name}",
        "status": status,
        "expected": status in ("PASS", "SKIP"),
        "summaryHtml": '<p><text-artifact artifact-id="test_log" /></p>',
        "artifacts": {
            "test_log": {
                "contents": encoded_log,
                "contentType": "text/plain",
            }
        },
        "tags": [
            {"key": "board", "value": target},
            {"key": "model", "value": model},
            {"key": "check_type", "value": check_type},
            {"key": "warn_only", "value": "true" if warn_only else "false"},
        ],
        "testMetadata": {"name": f"{target}/{model} {check_name}"},
    }
    if status == "FAIL":
        result["failureReason"] = {
            "primaryErrorMessage": _extract_primary_error(summary, error_lines)
        }
    return result


def report_to_resultdb(report_path: pathlib.Path) -> list[dict[str, object]]:
    """Loads a UI RO-interop JSON report and translates all test results.

    Args:
        report_path: Path to ``ui_rointerop_results.json``.

    Returns:
        List of ResultDB ``TestResult`` dictionaries.
    """
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(report, dict):
        return []
    warn_only = bool(report.get("warn_only", True))
    raw_results = report.get("results")
    if not isinstance(raw_results, list):
        return []
    return [
        entry_to_resultdb(entry, warn_only=warn_only)
        for entry in raw_results
        if isinstance(entry, dict)
    ]


def upload_results(
    results: Sequence[Mapping[str, object]],
    batch_size: int = _RESULTSINK_BATCH_SIZE,
) -> int:
    """Uploads translated test results to the active ResultSink endpoint.

    Args:
        results: ResultDB ``TestResult`` dictionaries to report.
        batch_size: Maximum number of results sent per HTTP RPC.

    Returns:
        Number of results uploaded, or ``0`` when ResultSink is unavailable.

    Raises:
        ValueError: If ``batch_size`` is not positive.
        RuntimeError: If ResultSink rejects a batch with an HTTP error.
    """
    if batch_size <= 0:
        raise ValueError(f"batch_size must be positive, got {batch_size}")
    if not results:
        return 0
    luci_context_path = os.environ.get("LUCI_CONTEXT")
    if not luci_context_path:
        return 0
    context = json.loads(
        pathlib.Path(luci_context_path).read_text(encoding="utf-8")
    )
    sink = context.get("result_sink")
    if not isinstance(sink, dict):
        return 0
    address = sink.get("address")
    auth_token = sink.get("auth_token")
    if not address or not auth_token:
        return 0

    endpoint = (
        f"http://{address}/prpc/luci.resultsink.v1.Sink/ReportTestResults"
    )
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"ResultSink {auth_token}",
    }
    opener = request.build_opener(request.ProxyHandler({}))
    for offset in range(0, len(results), batch_size):
        batch = list(results[offset : offset + batch_size])
        body = json.dumps({"testResults": batch}).encode("utf-8")
        http_request = request.Request(
            endpoint, data=body, headers=headers, method="POST"
        )
        try:
            with opener.open(
                http_request, timeout=_RESULTSINK_TIMEOUT_SECONDS
            ) as response:
                response.read()
        except urllib_error.HTTPError as error:
            response_body = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"ResultSink HTTP {error.code}: {response_body}"
            ) from error
    return len(results)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for converting and uploading UI RO-interop results.

    Args:
        argv: Optional command-line argument sequence.

    Returns:
        Process exit status code (``0`` on success).
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=pathlib.Path, required=True)
    parser.add_argument("--upload", action="store_true", default=False)
    args = parser.parse_args(argv)
    resultdb_results = report_to_resultdb(args.results)
    if args.upload:
        upload_results(resultdb_results)
    else:
        print(json.dumps(resultdb_results, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
