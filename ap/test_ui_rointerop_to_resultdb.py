#!/usr/bin/env python3
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for ap.ui_rointerop_to_resultdb."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import pathlib
import shutil
import tempfile
import unittest
from unittest import mock
from urllib import error as urllib_error

import ui_rointerop_to_resultdb


class _FakeHttpResponse:
    """Minimal context-managed response returned by mocked urlopen."""

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_exception_info: object) -> None:
        return None

    def read(self) -> bytes:
        """Returns empty response payload."""
        return b""


class UiRointeropToResultdbTest(unittest.TestCase):
    """Tests ResultDB translation and batched ResultSink uploads."""

    def test_given_report_when_converted_then_formats_pass_fail_and_skip(
        self,
    ) -> None:
        report = {
            "warn_only": True,
            "results": [
                {
                    "target": "fatcat",
                    "model": "lapis",
                    "check_name": "self",
                    "status": "PASS",
                    "summary": "PASS: validated 932 case(s)",
                    "error_lines": [],
                },
                {
                    "target": "fatcat",
                    "model": "lapis",
                    "check_name": "shipped-ro:lapis.16650.89.0.tar.bz2",
                    "status": "FAIL",
                    "summary": "FAIL: 339/353 case(s) failed",
                    "error_lines": [
                        "FAIL [rw/en/Firmware sync]: returned 0x100c0005",
                        (
                            "load_cached_bitmap: File '/tmp/ui_rointerop_abc/"
                            "shipped_0/bmpblk/ic_construction.bmp' not found"
                        ),
                    ],
                },
                {
                    "target": "staryu",
                    "model": "wugtrio",
                    "check_name": "shipped-ro:Wugtrio.15194.338.0.tbz2",
                    "status": "SKIP",
                    "summary": "RO tarball unavailable",
                    "error_lines": [],
                },
            ],
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            report_path = pathlib.Path(temporary_directory) / "report.json"
            report_path.write_text(json.dumps(report), encoding="utf-8")
            translated = ui_rointerop_to_resultdb.report_to_resultdb(
                report_path
            )

        self.assertEqual(len(translated), 3)
        self.assertEqual(
            translated[0]["testId"], "ui_rointerop/fatcat/lapis/self"
        )
        self.assertTrue(translated[0]["expected"])
        self.assertNotIn("failureReason", translated[0])

        failure = translated[1]
        self.assertFalse(failure["expected"])
        self.assertEqual(
            failure["failureReason"],
            {
                "primaryErrorMessage": (
                    "FAIL: 339/353 case(s) failed "
                    "(missing bmpblk/ic_construction.bmp)"
                )
            },
        )
        decoded_log = base64.b64decode(
            failure["artifacts"]["test_log"]["contents"]
        ).decode("utf-8")
        self.assertEqual(
            failure["artifacts"]["test_log"]["contentType"], "text/plain"
        )
        self.assertIn("ic_construction.bmp", decoded_log)
        self.assertTrue(translated[2]["expected"])

    def test_given_self_and_locale_errors_when_converted_then_normalizes_paths(
        self,
    ) -> None:
        self_entry = {
            "target": "fatcat",
            "model": "lapis",
            "check_name": "self",
            "status": None,
            "summary": (
                "File '/tmp/ui_rointerop_xyz/model_0_fatcat_lapis/"
                "candidate_ro/vbgfx.bin' not found"
            ),
            "error_lines": [
                (
                    "File '/tmp/ui_rointerop_xyz/model_0_fatcat_lapis/"
                    "candidate_ro/vbgfx.bin' not found"
                )
            ],
        }
        locale_entry = {
            "target": "atria",
            "model": "atria",
            "check_name": "self",
            "status": "BOGUS",
            "summary": "FAIL",
            "error_lines": [
                (
                    "Locale list not found: /tmp/ui_rointerop_xyz/"
                    "model_0_atria_atria/candidate_ro/locales"
                )
            ],
        }
        self_result = ui_rointerop_to_resultdb.entry_to_resultdb(
            self_entry, warn_only=True
        )
        locale_result = ui_rointerop_to_resultdb.entry_to_resultdb(
            locale_entry, warn_only=True
        )

        self.assertEqual(self_result["status"], "FAIL")
        self.assertEqual(
            self_result["failureReason"],
            {"primaryErrorMessage": "missing candidate_ro/vbgfx.bin"},
        )
        self_log = base64.b64decode(
            self_result["artifacts"]["test_log"]["contents"]
        ).decode("utf-8")
        self.assertEqual(len(self_log.splitlines()), 1)

        self.assertEqual(locale_result["status"], "FAIL")
        self.assertEqual(
            locale_result["failureReason"],
            {
                "primaryErrorMessage": (
                    "FAIL (missing locale list candidate_ro/locales)"
                )
            },
        )

    def test_given_many_results_when_uploaded_then_batches_resultsink_rpcs(
        self,
    ) -> None:
        exit_stack = contextlib.ExitStack()
        self.addCleanup(exit_stack.close)
        temporary_directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temporary_directory)
        context_path = pathlib.Path(temporary_directory) / "luci.json"
        mock_opener = mock.MagicMock()
        mock_opener.open.return_value = _FakeHttpResponse()
        exit_stack.enter_context(
            mock.patch.object(
                ui_rointerop_to_resultdb.request,
                "build_opener",
                autospec=True,
                return_value=mock_opener,
            )
        )
        exit_stack.enter_context(
            mock.patch.dict(
                os.environ, {"LUCI_CONTEXT": str(context_path)}, clear=True
            )
        )
        context_path.write_text(
            json.dumps(
                {
                    "result_sink": {
                        "address": "127.0.0.1:12345",
                        "auth_token": "secret-token",
                    }
                }
            ),
            encoding="utf-8",
        )
        results = [{"testId": f"t/{index}"} for index in range(5)]
        uploaded = ui_rointerop_to_resultdb.upload_results(
            results, batch_size=2
        )

        self.assertEqual(uploaded, 5)
        self.assertEqual(mock_opener.open.call_count, 3)
        first_request = mock_opener.open.call_args_list[0].args[0]
        self.assertEqual(
            first_request.full_url,
            "http://127.0.0.1:12345/prpc/luci.resultsink.v1.Sink/"
            "ReportTestResults",
        )
        self.assertEqual(
            first_request.get_header("Authorization"),
            "ResultSink secret-token",
        )
        batch_sizes = [
            len(json.loads(call.args[0].data.decode("utf-8"))["testResults"])
            for call in mock_opener.open.call_args_list
        ]
        self.assertEqual(batch_sizes, [2, 2, 1])

    def test_given_http_error_when_uploaded_then_surfaces_response_body(
        self,
    ) -> None:
        exit_stack = contextlib.ExitStack()
        self.addCleanup(exit_stack.close)
        temporary_directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temporary_directory)
        context_path = pathlib.Path(temporary_directory) / "luci.json"
        mock_opener = mock.MagicMock()
        mock_opener.open.side_effect = urllib_error.HTTPError(
            url="http://127.0.0.1:12345/prpc",
            code=400,
            msg="Bad Request",
            hdrs={},
            fp=io.BytesIO(b"invalid testId"),
        )
        exit_stack.enter_context(
            mock.patch.object(
                ui_rointerop_to_resultdb.request,
                "build_opener",
                autospec=True,
                return_value=mock_opener,
            )
        )
        exit_stack.enter_context(
            mock.patch.dict(
                os.environ, {"LUCI_CONTEXT": str(context_path)}, clear=True
            )
        )
        context_path.write_text(
            json.dumps(
                {
                    "result_sink": {
                        "address": "127.0.0.1:12345",
                        "auth_token": "secret-token",
                    }
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(
            RuntimeError, "ResultSink HTTP 400: invalid testId"
        ):
            ui_rointerop_to_resultdb.upload_results([{"testId": "t/0"}])

    def test_given_no_luci_context_when_uploaded_then_returns_zero(
        self,
    ) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                ui_rointerop_to_resultdb.upload_results([{"testId": "t/0"}]), 0
            )

    @mock.patch.object(
        ui_rointerop_to_resultdb,
        "upload_results",
        autospec=True,
        return_value=1,
    )
    def test_given_cli_upload_flag_when_main_runs_then_uploads_report(
        self, mock_upload: mock.MagicMock
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            report_path = pathlib.Path(temporary_directory) / "report.json"
            report_path.write_text(
                json.dumps(
                    {
                        "warn_only": True,
                        "results": [
                            {
                                "target": "fatcat",
                                "model": "lapis",
                                "check_name": "self",
                                "status": "PASS",
                                "summary": "PASS",
                                "error_lines": [],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            exit_code = ui_rointerop_to_resultdb.main(
                ["--results", str(report_path), "--upload"]
            )

        self.assertEqual(exit_code, 0)
        mock_upload.assert_called_once()
        self.assertEqual(len(mock_upload.call_args.args[0]), 1)


if __name__ == "__main__":
    unittest.main()
