# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for ap.firmware_builder."""

import argparse
from collections.abc import Mapping
import contextlib
import io
import os
import unittest
from unittest import mock

import firmware_builder


class FirmwareBuilderBuildEnvTest(unittest.TestCase):
    """Unit tests for USE environment handling in ``firmware_builder.build``."""

    def _run_build(
        self, env_vars: Mapping[str, str], *, avb_enabled: bool
    ) -> list[dict[str, str]]:
        """Runs ``firmware_builder.build`` with mocked env and subprocess.

        Args:
            env_vars: Initial ``os.environ`` mapping for the test.
            avb_enabled: Value of ``opts.avb_enabled``.

        Returns:
            List of ``env`` dictionaries passed to ``subprocess.run``.
        """
        opts = argparse.Namespace(
            firmware_targets="bluey",
            avb_enabled=avb_enabled,
        )
        with (
            mock.patch.dict(os.environ, env_vars, clear=True),
            mock.patch.object(
                firmware_builder.subprocess,
                "run",
                autospec=True,
                spec_set=True,
            ) as mock_run,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = firmware_builder.build(opts)

        self.assertEqual(rc, 0)
        self.assertEqual(
            [call.args[0] for call in mock_run.call_args_list],
            [
                ["setup_board", "-b", "bluey", "--force"],
                ["cros", "ap", "build", "--build-target=bluey"],
            ],
        )
        for call in mock_run.call_args_list:
            self.assertTrue(call.kwargs["check"])
        return [call.kwargs["env"] for call in mock_run.call_args_list]

    def test_given_avb_enabled_when_use_unset_then_sets_avb(self) -> None:
        envs = self._run_build({"PATH": "/usr/bin"}, avb_enabled=True)
        for env in envs:
            self.assertEqual(env["USE"], "avb")
            self.assertEqual(env["PATH"], "/usr/bin")

    def test_given_avb_enabled_when_use_empty_then_sets_avb(self) -> None:
        for raw_use in ("", "   "):
            with self.subTest(raw_use=raw_use):
                envs = self._run_build({"USE": raw_use}, avb_enabled=True)
                for env in envs:
                    self.assertEqual(env["USE"], "avb")

    def test_given_avb_enabled_when_use_has_other_flag_then_appends_avb(
        self,
    ) -> None:
        envs = self._run_build({"USE": "chrome_internal"}, avb_enabled=True)
        for env in envs:
            self.assertEqual(env["USE"], "chrome_internal avb")

    def test_given_avb_enabled_when_use_already_has_avb_then_deduplicates(
        self,
    ) -> None:
        envs = self._run_build({"USE": "chrome_internal avb"}, avb_enabled=True)
        for env in envs:
            self.assertEqual(env["USE"], "chrome_internal avb")

    def test_given_avb_enabled_when_use_has_avb_then_negated_then_enables_avb(
        self,
    ) -> None:
        envs = self._run_build(
            {"USE": "chrome_internal avb -avb"}, avb_enabled=True
        )
        for env in envs:
            self.assertEqual(env["USE"], "chrome_internal avb")

    def test_given_avb_enabled_when_use_has_negated_avb_then_preserves_order(
        self,
    ) -> None:
        envs = self._run_build(
            {"USE": "chrome_internal -avb foo"}, avb_enabled=True
        )
        for env in envs:
            self.assertEqual(env["USE"], "chrome_internal foo avb")

    def test_given_avb_enabled_when_toggled_flags_then_preserves_order(
        self,
    ) -> None:
        envs = self._run_build(
            {"USE": "-foo foo chrome_internal -avb"}, avb_enabled=True
        )
        for env in envs:
            self.assertEqual(env["USE"], "-foo foo chrome_internal avb")

    def test_given_avb_disabled_when_use_set_then_preserves_use(self) -> None:
        envs = self._run_build({"USE": "chrome_internal"}, avb_enabled=False)
        for env in envs:
            self.assertEqual(env["USE"], "chrome_internal")

    def test_given_avb_disabled_when_use_unset_then_omits_use(self) -> None:
        envs = self._run_build({"PATH": "/usr/bin"}, avb_enabled=False)
        for env in envs:
            self.assertNotIn("USE", env)
            self.assertEqual(env["PATH"], "/usr/bin")


if __name__ == "__main__":
    unittest.main()
