# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for ap.firmware_builder."""

import argparse
from collections.abc import Mapping
import contextlib
import fcntl
import io
import itertools
import json
import os
import pathlib
import subprocess
import tarfile
import tempfile
import threading
import types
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


class FirmwareBuilderTest(unittest.TestCase):
    """Unit tests for AP firmware_builder functions."""

    def setUp(self):
        super().setUp()
        env_patch = mock.patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        os.environ.pop("LUCI_CONTEXT", None)
        self.addCleanup(env_patch.stop)

    def test_get_build_env_preserves_use_and_adds_avb(self):
        """Verify get_build_env preserves existing flags and adds avb."""
        with mock.patch.dict(
            os.environ, {"USE": "chrome_internal shard_index_1"}, clear=True
        ):
            opts = argparse.Namespace(avb_enabled=True)
            env = firmware_builder.get_build_env(opts)
            self.assertEqual(
                env.get("USE"), "chrome_internal shard_index_1 avb"
            )

    def test_get_build_env_avb_disabled(self):
        """Verify get_build_env does not add avb when disabled."""
        with mock.patch.dict(
            os.environ, {"USE": "chrome_internal"}, clear=True
        ):
            opts = argparse.Namespace(avb_enabled=False)
            env = firmware_builder.get_build_env(opts)
            self.assertEqual(env.get("USE"), "chrome_internal")

    def test_get_build_env_avb_deduplication(self):
        """Verify avb flag is not duplicated if already present."""
        with mock.patch.dict(os.environ, {"USE": "avb"}, clear=True):
            opts = argparse.Namespace(avb_enabled=True)
            env = firmware_builder.get_build_env(opts)
            self.assertEqual(env.get("USE"), "avb")

    def test_get_build_env_empty(self):
        """Verify get_build_env works when USE is not in os.environ."""
        with mock.patch.dict(os.environ, {}, clear=True):
            opts = argparse.Namespace(avb_enabled=False)
            env = firmware_builder.get_build_env(opts)
            self.assertNotIn("USE", env)

            opts_avb = argparse.Namespace(avb_enabled=True)
            env_avb = firmware_builder.get_build_env(opts_avb)
            self.assertEqual(env_avb.get("USE"), "avb")

    @mock.patch(
        "firmware_builder.ui_rointerop.run_ui_rointerop_tests", return_value=0
    )
    @mock.patch("firmware_builder.subprocess.run")
    @mock.patch("firmware_builder.log_cmd")
    def test_test_runs_build_packages_before_unit_tests(
        self, mock_log, mock_run, mock_ui_rointerop
    ):
        """Verify test() runs host tests, build-packages, and board tests."""
        del mock_log
        with mock.patch.dict(
            os.environ, {"USE": "chrome_internal"}, clear=True
        ):
            opts = argparse.Namespace(
                firmware_targets=" brya , ",
                avb_enabled=True,
                cpus=4,
            )
            self.assertEqual(firmware_builder.test(opts), 0)
            self.assertEqual(mock_run.call_count, 3)

            host_cmd = mock_run.call_args_list[0][0][0]
            host_env = mock_run.call_args_list[0][1].get("env", {})
            self.assertEqual(host_cmd[0], "cros_run_unit_tests")
            self.assertIn("--host", host_cmd)
            host_pkg_arg = host_cmd[host_cmd.index("--packages") + 1]
            self.assertEqual(
                host_pkg_arg.split(),
                list(firmware_builder.HOST_TEST_PACKAGES),
            )
            self.assertEqual(host_env.get("USE"), "chrome_internal avb")

            build_pkg_cmd = mock_run.call_args_list[1][0][0]
            self.assertEqual(
                build_pkg_cmd[:5],
                ["cros", "build-packages", "-v", "--board", "brya"],
            )
            for pkg in firmware_builder.BOARD_BUILD_PACKAGES:
                self.assertIn(pkg, build_pkg_cmd)
            self.assertNotIn("sys-apps/coreboot-utils", build_pkg_cmd)

            board_test_cmd = mock_run.call_args_list[2][0][0]
            board_pkg_arg = board_test_cmd[
                board_test_cmd.index("--packages") + 1
            ]
            self.assertEqual(
                board_pkg_arg.split(),
                list(firmware_builder.BOARD_TEST_PACKAGES),
            )
            mock_ui_rointerop.assert_called_once_with(
                firmware_targets=["brya"],
                checkout_root=firmware_builder.ROOT_DIR,
                cpus=4,
                warn_only=True,
            )

    def test_get_sharded_targets_round_robin_and_use_flags(self):
        """Verify 1-based round-robin slicing, empty shards, and USE parsing."""
        targets_str = "t1,t2,t3,t4,t5"
        for idx, exp in ((1, ["t1", "t4"]), (2, ["t2", "t5"]), (3, ["t3"])):
            opts = argparse.Namespace(
                firmware_targets=targets_str, shard_count=3, shard_index=idx
            )
            self.assertEqual(firmware_builder.get_sharded_targets(opts), exp)

        empty_opts = argparse.Namespace(
            firmware_targets="t1,t2", shard_count=6, shard_index=4
        )
        self.assertEqual(firmware_builder.get_sharded_targets(empty_opts), [])

        with mock.patch.dict(
            os.environ,
            {"USE": "chrome_internal shard_count_4 shard_index_2"},
            clear=True,
        ):
            use_opts = argparse.Namespace(firmware_targets="t1,t2,t3,t4")
            self.assertEqual(
                firmware_builder.get_sharded_targets(use_opts), ["t2"]
            )

    def test_get_sharded_targets_invalid_index(self):
        """Verify ValueError on out-of-range or non-positive shard indices."""
        for idx in (0, 5):
            opts = argparse.Namespace(
                firmware_targets="t1,t2", shard_count=4, shard_index=idx
            )
            with self.assertRaises(ValueError):
                firmware_builder.get_sharded_targets(opts)

    def test_get_sharded_targets_balances_build_cost_and_preserves_order(self):
        """Verify costly targets balance shards while keeping input order."""
        costs = types.MappingProxyType({"a": 10, "b": 9, "c": 2, "d": 1})
        with mock.patch.object(firmware_builder, "TARGET_BUILD_COST", costs):
            shards = [
                firmware_builder.get_sharded_targets(
                    argparse.Namespace(
                        firmware_targets="a,c,b,d", shard_count=2, shard_index=i
                    )
                )
                for i in (1, 2)
            ]
        # Shard 1 gets a+d (11) and shard 2 gets b+c (11), each in input order.
        self.assertEqual(shards, [["a", "d"], ["c", "b"]])

    def test_get_sharded_targets_default_cost_and_empty_targets(self):
        """Verify unlisted boards use default cost and empty input is safe."""
        heavy = firmware_builder.DEFAULT_TARGET_BUILD_COST * 3
        costs = types.MappingProxyType({"heavy": heavy})
        with mock.patch.object(firmware_builder, "TARGET_BUILD_COST", costs):
            shards = [
                firmware_builder.get_sharded_targets(
                    argparse.Namespace(
                        firmware_targets="u1,heavy,u2,u3",
                        shard_count=2,
                        shard_index=i,
                    )
                )
                for i in (1, 2)
            ]
        # Three unlisted boards (3 * default) balance opposite one heavy board.
        self.assertEqual(shards, [["heavy"], ["u1", "u2", "u3"]])
        self.assertEqual(
            firmware_builder.get_sharded_targets(
                argparse.Namespace(
                    firmware_targets="", shard_count=3, shard_index=1
                )
            ),
            [],
        )

    def test_get_sharded_targets_splits_heavy_boards_on_cq_and_al(self):
        """Regression test for b/598062831 shard imbalance on CQ and AL CQ.

        Round-robin slicing put brya and nissa on shard 4 of 5 on
        firmware-ap-cq, and brya, fatcat, nissa, and skywalker all on shard 3
        of 3 on firmware-ap-al-cq. Preserving intra-shard input order also
        keeps ARM64 coverage in postsubmit's firmware_targets[:1] selection.
        """
        cros_targets = (
            "asurada,brask,brox,brya,cherry,corsola,dedede,geralt,grunt,"
            "guybrush,hatch,jacuzzi,kukui,nissa,puff,rex,skyrim,staryu,"
            "strongbad,trogdor,volteer,zork"
        )
        cros_shards = [
            firmware_builder.get_sharded_targets(
                argparse.Namespace(
                    firmware_targets=cros_targets, shard_count=5, shard_index=i
                )
            )
            for i in range(1, 6)
        ]
        self.assertCountEqual(
            list(itertools.chain.from_iterable(cros_shards)),
            cros_targets.split(","),
        )
        self.assertFalse(
            any("brya" in shard and "nissa" in shard for shard in cros_shards)
        )
        # Intra-shard input order stays sorted alphabetically and keeps ARM64
        # boards (asurada, geralt) in shard[0] for postsubmit 1-board tests.
        for shard in cros_shards:
            self.assertEqual(shard, sorted(shard))
        cros_first = {shard[0] for shard in cros_shards}
        self.assertTrue({"asurada", "geralt"}.issubset(cros_first))

        al_targets = (
            "atria,bluey,brya,calypso,dougie,fatcat,geralt,jedi,nissa,"
            "ocelot,rauru,skywalker,tanjiro"
        )
        al_shards = [
            firmware_builder.get_sharded_targets(
                argparse.Namespace(
                    firmware_targets=al_targets, shard_count=3, shard_index=i
                )
            )
            for i in range(1, 4)
        ]
        self.assertCountEqual(
            list(itertools.chain.from_iterable(al_shards)),
            al_targets.split(","),
        )
        # brya, fatcat, and nissa must land on three distinct shards.
        heavy_shards = {
            idx
            for idx, shard in enumerate(al_shards)
            if any(b in shard for b in ("brya", "fatcat", "nissa"))
        }
        self.assertEqual(len(heavy_shards), 3)
        for shard in al_shards:
            self.assertEqual(shard, sorted(shard))
        al_first = {shard[0] for shard in al_shards}
        self.assertIn("bluey", al_first)

    def test_get_sharded_targets_single_shard_preserves_order(self):
        """Verify shard_count=1 preserves input order without cost sorting."""
        opts = argparse.Namespace(
            firmware_targets="cherry,nissa,brya", shard_count=1, shard_index=1
        )
        self.assertEqual(
            firmware_builder.get_sharded_targets(opts),
            ["cherry", "nissa", "brya"],
        )

    @mock.patch(
        "firmware_builder.ui_rointerop.run_ui_rointerop_tests", return_value=0
    )
    @mock.patch("firmware_builder.write_metadata")
    @mock.patch("firmware_builder.subprocess.run")
    @mock.patch("firmware_builder.log_cmd")
    def test_sharded_build_test_and_bundle_behavior(
        self, _mock_log, mock_run, mock_write_meta, mock_ui_rointerop
    ):
        """Verify empty shards succeed and host tests run only on shard 1."""
        with tempfile.TemporaryDirectory() as tmpdir:
            empty_shard = argparse.Namespace(
                firmware_targets="t1,t2",
                shard_count=4,
                shard_index=3,
                avb_enabled=False,
                output_dir=os.path.join(tmpdir, "bundle"),
                metadata=os.path.join(tmpdir, "meta"),
                bcs_version="1234.0.0",
            )
            self.assertEqual(firmware_builder.build(empty_shard), 0)
            self.assertEqual(firmware_builder.test(empty_shard), 0)
            mock_run.assert_not_called()
            mock_ui_rointerop.assert_not_called()
            self.assertEqual(firmware_builder.bundle(empty_shard), 0)
            mock_write_meta.assert_called_once()

        shard2 = argparse.Namespace(
            firmware_targets="t1,t2",
            shard_count=4,
            shard_index=2,
            avb_enabled=False,
            cpus=2,
        )
        self.assertEqual(firmware_builder.test(shard2), 0)
        self.assertEqual(mock_run.call_count, 2)
        self.assertEqual(
            mock_run.call_args_list[0][0][0][:5],
            ["cros", "build-packages", "-v", "--board", "t2"],
        )
        mock_ui_rointerop.assert_called_once_with(
            firmware_targets=["t2"],
            checkout_root=firmware_builder.ROOT_DIR,
            cpus=2,
            warn_only=True,
        )

    def test_parse_and_normalize_lcov_info(self):
        """Verify LCOV parsing, vboot resolution, and /usr/local retention."""
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            base_dir = root / "src/platform/depthcharge"
            vb_file = root / "src/platform/vboot_reference/firmware/2lib/2api.c"
            base_dir.mkdir(parents=True)
            vb_file.parent.mkdir(parents=True)
            (base_dir / "file.c").write_text("int x;\n", encoding="utf-8")
            vb_file.write_text("int vb;\n", encoding="utf-8")
            info_file = base_dir / "test.info"
            info_file.write_text(
                "TN:\nSF:file.c\nLF:100\nLH:80\nend_of_record\n"
                "TN:\nSF:firmware/2lib/2api.c\nend_of_record\n"
                "TN:\nSF:/usr/lib/gcc/x86_64/15/include/cpuid.h\n"
                "end_of_record\n"
                "TN:\nSF:/usr/local/google/home/dev/src/cb.c\n"
                "end_of_record\n",
                encoding="utf-8",
            )
            self.assertEqual(
                firmware_builder.parse_lcov_coverage(info_file), (80, 100)
            )
            firmware_builder.normalize_lcov_info(
                info_file, str(base_dir), str(root)
            )
            content = info_file.read_text(encoding="utf-8")
            self.assertIn(f"SF:{(base_dir / 'file.c').resolve()}", content)
            self.assertIn(f"SF:{vb_file.resolve()}", content)
            self.assertNotIn("cpuid.h", content)
            self.assertIn("/usr/local/google/home/dev/src/cb.c", content)

    @mock.patch("firmware_builder._lcov_major_version", return_value=2)
    @mock.patch("firmware_builder.subprocess.run")
    @mock.patch("firmware_builder.log_cmd")
    def test_merge_and_collect_ap_lcov(self, _mock_log, mock_run, mock_ver):
        """Verify LCOV 1.x/2.x flags, baseline targets, and fail-closed run."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            i1 = tmp / "1.info"
            i2 = tmp / "2.info"
            i1.write_text(
                "TN:\nSF:/a.c\nDA:1,1\nDA:2,0\nend_of_record\n",
                encoding="utf-8",
            )
            i2.write_text(
                "TN:\nSF:/a.c\nDA:2,3\nend_of_record\n",
                encoding="utf-8",
            )
            out = tmp / "merged.info"
            self.assertTrue(
                firmware_builder.pure_python_lcov_merge([i1, i2], out)
            )
            self.assertIn("DA:2,3", out.read_text(encoding="utf-8"))

            self.assertTrue(firmware_builder.merge_lcov_files([i1, i2], out))
            lcov2_cmd = mock_run.call_args[0][0]
            self.assertIn("branch_coverage=1", lcov2_cmd)
            self.assertIn("--ignore-errors", lcov2_cmd)

            mock_ver.return_value = 1
            self.assertTrue(firmware_builder.merge_lcov_files([i1, i2], out))
            lcov1_cmd = mock_run.call_args[0][0]
            self.assertIn("lcov_branch_coverage=1", lcov1_cmd)
            self.assertNotIn("--ignore-errors", lcov1_cmd)

            cb_dir = tmp / "src/third_party/coreboot"
            lp_dir = cb_dir / "payloads/libpayload"
            for d in (cb_dir, lp_dir):
                (d / "tests").mkdir(parents=True)
                (d / "Makefile").write_text("# mk\n", encoding="utf-8")
                (d / "tests/Makefile.mk").write_text("# mk\n", encoding="utf-8")

            mock_run.reset_mock()
            firmware_builder.collect_ap_lcov(tmp, tmp / "work", cpus=2)
            cmds = [c[0][0] for c in mock_run.call_args_list]
            cb_cmds = [c for c in cmds if str(cb_dir) in c]
            lp_cmds = [c for c in cmds if str(lp_dir) in c]
            self.assertEqual(
                [c[-1] for c in cb_cmds],
                ["unit-tests", "coverage-init", "coverage-report"],
            )
            self.assertTrue(all("COV_CORE_BASELINE=1" in c for c in cb_cmds))
            self.assertEqual(
                [c[-1] for c in lp_cmds],
                ["unit-tests", "coverage-init", "coverage-report"],
            )
            self.assertTrue(all("COV_BASELINE=1" in c for c in lp_cmds))

            mock_run.side_effect = subprocess.CalledProcessError(2, ["make"])
            with self.assertRaises(subprocess.CalledProcessError):
                firmware_builder.collect_ap_lcov(tmp, tmp / "work", cpus=2)

    @mock.patch(
        "firmware_builder.ui_rointerop.run_ui_rointerop_tests", return_value=0
    )
    @mock.patch("firmware_builder.repository_prep.find_checkout")
    @mock.patch("firmware_builder.collect_ap_lcov")
    @mock.patch("firmware_builder.subprocess.run")
    def test_code_coverage_build_and_test_gating(
        self, mock_run, mock_collect, mock_find_checkout, mock_ui_rointerop
    ):
        """Verify --code-coverage skips ROMs, clamps cpus, and gates shard 1."""
        ns = argparse.Namespace
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            mock_find_checkout.return_value = tmp
            b_metrics = tmp / "build_metrics.json"
            cov_b = ns(
                firmware_targets="brya",
                code_coverage=True,
                metrics=str(b_metrics),
            )
            self.assertEqual(firmware_builder.build(cov_b), 0)
            mock_run.assert_not_called()
            self.assertTrue(b_metrics.is_file())

            s2 = ns(
                firmware_targets="brya,skyrim",
                code_coverage=True,
                shard_count=2,
                shard_index=2,
            )
            self.assertEqual(firmware_builder.test(s2), 0)
            mock_collect.assert_not_called()

            mock_collect.return_value = None
            self.assertEqual(
                firmware_builder.test(
                    ns(code_coverage=True, firmware_targets="", cpus=0)
                ),
                1,
            )
            self.assertEqual(mock_collect.call_args[1]["cpus"], 1)

            fake_lcov = tmp / "lcov.info"
            fake_lcov.write_text(
                "TN:\nSF:/src/a.c\nLF:50\nLH:40\nend_of_record\n",
                encoding="utf-8",
            )
            t_metrics = tmp / "test_metrics.json"
            mock_collect.return_value = fake_lcov
            cov_t = ns(
                firmware_targets="brya",
                code_coverage=True,
                cpus=4,
                metrics=str(t_metrics),
            )
            self.assertEqual(firmware_builder.test(cov_t), 0)
            mock_ui_rointerop.assert_not_called()
            data = json.loads(t_metrics.read_text(encoding="utf-8"))
            self.assertEqual(data["value"][0]["coveragePercent"], 80.0)
            parsed = firmware_builder.parse_args(
                ["--cpus", "8", "--code-coverage", "test"]
            )
            self.assertEqual((parsed.cpus, parsed.code_coverage), (8, True))

    @mock.patch("firmware_builder.repository_prep.find_checkout")
    def test_bundle_coverage_relative_dir_and_existing_lcov(
        self, mock_find_checkout
    ):
        """Verify bundle packages existing or placeholder lcov into rel dir."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            mock_find_checkout.return_value = tmp
            prev_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                opts = argparse.Namespace(
                    firmware_targets="brya",
                    output_dir="rel_bundle",
                    metadata="meta.json",
                    bcs_version="1.0",
                    code_coverage=True,
                )
                self.assertEqual(firmware_builder.bundle(opts), 0)
                self.assertTrue((tmp / "rel_bundle/coverage.tbz2").is_file())
                self.assertFalse((tmp / "rel_bundle/lcov.info").exists())

                work_dir = tmp / "build/ap"
                work_dir.mkdir(parents=True)
                (work_dir / "lcov.info").write_text(
                    "TN:\nSF:/src/a.c\nLF:2\nLH:1\nend_of_record\n",
                    encoding="utf-8",
                )
                self.assertEqual(firmware_builder.bundle(opts), 0)
                with tarfile.open(tmp / "rel_bundle/coverage.tbz2") as tf:
                    self.assertIn(
                        "LF:2", tf.extractfile("lcov.info").read().decode()
                    )
            finally:
                os.chdir(prev_cwd)

    def test_parse_args_html_flag_default_and_enabled(self):
        """Verify --html defaults to False and parses when set (b/578963400)."""
        self.assertFalse(
            firmware_builder.parse_args(["--code-coverage", "bundle"]).html
        )
        self.assertTrue(
            firmware_builder.parse_args(
                ["--code-coverage", "--html", "bundle"]
            ).html
        )

    @mock.patch("firmware_builder.repository_prep.find_checkout")
    def test_bundle_coverage_html_skips_missing_empty_or_recordless_lcov(
        self, mock_find_checkout
    ):
        """Verify --html skips genhtml when lcov.info has no SF: records."""
        for label, content in (
            ("missing", None),
            ("empty", ""),
            ("recordless", "TN:\n"),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                tmp = pathlib.Path(td)
                mock_find_checkout.return_value = tmp
                if content is not None:
                    work_dir = tmp / "build/ap"
                    work_dir.mkdir(parents=True)
                    (work_dir / "lcov.info").write_text(
                        content, encoding="utf-8"
                    )
                bundle_dir = tmp / "bundle"
                meta_file = tmp / "meta.json"
                opts = argparse.Namespace(
                    firmware_targets="brya",
                    output_dir=str(bundle_dir),
                    metadata=str(meta_file),
                    bcs_version="1.0",
                    code_coverage=True,
                    html=True,
                )
                with (
                    mock.patch.dict(os.environ, {}, clear=True),
                    mock.patch("firmware_builder.log_cmd"),
                    mock.patch.object(
                        firmware_builder.subprocess,
                        "run",
                        autospec=True,
                        spec_set=True,
                    ) as mock_run,
                ):
                    self.assertEqual(firmware_builder.bundle(opts), 0)
                cmds = [c.args[0] for c in mock_run.call_args_list]
                self.assertEqual([cmd[0] for cmd in cmds], ["tar"])
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                self.assertEqual(
                    [o["fileName"] for o in meta["objects"]],
                    ["coverage.tbz2"],
                )

    @mock.patch("firmware_builder.repository_prep.find_checkout")
    def test_bundle_coverage_html_lcov_v1_and_v2_flags(
        self, mock_find_checkout
    ):
        """Verify --html invokes genhtml with LCOV 1.x vs 2.x flags."""
        for major in (1, 2):
            with (
                self.subTest(lcov_major=major),
                tempfile.TemporaryDirectory() as td,
            ):
                tmp = pathlib.Path(td)
                mock_find_checkout.return_value = tmp
                work_dir = tmp / "build/ap"
                work_dir.mkdir(parents=True)
                lcov_path = work_dir / "lcov.info"
                lcov_path.write_text(
                    "TN:\nSF:src/a.c\nDA:1,1\nLF:1\nLH:1\nend_of_record\n",
                    encoding="utf-8",
                )
                bundle_dir = tmp / "bundle"
                meta_file = tmp / "meta.json"
                opts = argparse.Namespace(
                    firmware_targets="brya",
                    output_dir=str(bundle_dir),
                    metadata=str(meta_file),
                    bcs_version="1.0",
                    code_coverage=True,
                    html=True,
                )
                with (
                    mock.patch.dict(os.environ, {}, clear=True),
                    mock.patch("firmware_builder.log_cmd"),
                    mock.patch.object(
                        firmware_builder,
                        "_lcov_major_version",
                        return_value=major,
                    ),
                    mock.patch.object(
                        firmware_builder.subprocess,
                        "run",
                        autospec=True,
                        spec_set=True,
                    ) as mock_run,
                ):
                    self.assertEqual(firmware_builder.bundle(opts), 0)
                genhtml_calls = [
                    c
                    for c in mock_run.call_args_list
                    if c.args[0][0] == "genhtml"
                ]
                self.assertEqual(len(genhtml_calls), 1)
                genhtml_cmd = genhtml_calls[0].args[0]
                self.assertIn("--branch-coverage", genhtml_cmd)
                self.assertIn(str((bundle_dir / "html").resolve()), genhtml_cmd)
                self.assertEqual(genhtml_cmd[-1], str(lcov_path.resolve()))
                self.assertEqual(genhtml_calls[0].kwargs["cwd"], tmp)
                if major >= 2:
                    self.assertIn("--synthesize-missing", genhtml_cmd)
                    self.assertIn("--ignore-errors", genhtml_cmd)
                else:
                    self.assertNotIn("--synthesize-missing", genhtml_cmd)
                    self.assertNotIn("--ignore-errors", genhtml_cmd)
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                html_objs = [
                    o for o in meta["objects"] if o["fileName"] == "html"
                ]
                self.assertEqual(len(html_objs), 1)
                self.assertIn("coverageHtml", html_objs[0])

    @mock.patch("firmware_builder.repository_prep.find_checkout")
    def test_bundle_coverage_html_without_code_coverage_flag(
        self, mock_find_checkout
    ):
        """Verify --html alone runs genhtml without tar/coverage.tbz2."""
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            mock_find_checkout.return_value = tmp
            work_dir = tmp / "build/ap"
            work_dir.mkdir(parents=True)
            (work_dir / "lcov.info").write_text(
                "TN:\nSF:src/a.c\nDA:1,1\nLF:1\nLH:1\nend_of_record\n",
                encoding="utf-8",
            )
            bundle_dir = tmp / "bundle"
            meta_file = tmp / "meta.json"
            opts = argparse.Namespace(
                firmware_targets="",
                output_dir=str(bundle_dir),
                metadata=str(meta_file),
                bcs_version="1.0",
                code_coverage=False,
                html=True,
            )
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch("firmware_builder.log_cmd"),
                mock.patch.object(
                    firmware_builder, "_lcov_major_version", return_value=2
                ),
                mock.patch.object(
                    firmware_builder.subprocess,
                    "run",
                    autospec=True,
                    spec_set=True,
                ) as mock_run,
            ):
                self.assertEqual(firmware_builder.bundle(opts), 0)
            cmds = [c.args[0][0] for c in mock_run.call_args_list]
            self.assertEqual(cmds, ["genhtml"])
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertEqual([o["fileName"] for o in meta["objects"]], ["html"])

    @mock.patch("firmware_builder.repository_prep.find_checkout")
    def test_bundle_coverage_html_respects_sharding_from_cli_and_env(
        self, mock_find_checkout
    ):
        """Verify --html skips genhtml on multi-shard CLI/USE/env runs."""
        cases = (
            ("cli_multi", {"shard_count": 2, "shard_index": 1}, {}, False),
            ("cli_single", {"shard_count": 1, "shard_index": 1}, {}, True),
            ("use_env", {}, {"USE": "shard_index_1 shard_count_2"}, False),
            (
                "fw_env",
                {},
                {"FIRMWARE_SHARD_INDEX": "2", "FIRMWARE_SHARD_COUNT": "3"},
                False,
            ),
        )
        for label, extra_opts, env_vars, expect_genhtml in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                tmp = pathlib.Path(td)
                mock_find_checkout.return_value = tmp
                work_dir = tmp / "build/ap"
                work_dir.mkdir(parents=True)
                (work_dir / "lcov.info").write_text(
                    "TN:\nSF:src/a.c\nDA:1,1\nLF:1\nLH:1\nend_of_record\n",
                    encoding="utf-8",
                )
                bundle_dir = tmp / "bundle"
                meta_file = tmp / "meta.json"
                opts = argparse.Namespace(
                    firmware_targets="brya",
                    output_dir=str(bundle_dir),
                    metadata=str(meta_file),
                    bcs_version="1.0",
                    code_coverage=True,
                    html=True,
                    **extra_opts,
                )
                with (
                    mock.patch.dict(os.environ, env_vars, clear=True),
                    mock.patch("firmware_builder.log_cmd"),
                    mock.patch.object(
                        firmware_builder, "_lcov_major_version", return_value=2
                    ),
                    mock.patch.object(
                        firmware_builder.subprocess,
                        "run",
                        autospec=True,
                        spec_set=True,
                    ) as mock_run,
                ):
                    self.assertEqual(firmware_builder.bundle(opts), 0)
                ran_genhtml = any(
                    c.args[0][0] == "genhtml" for c in mock_run.call_args_list
                )
                self.assertEqual(ran_genhtml, expect_genhtml)

    @mock.patch("firmware_builder.repository_prep.prepared_workspace")
    @mock.patch("firmware_builder.repository_prep.find_checkout")
    def test_merge_shards_outputs_json_for_subdirs_and_fails_closed(
        self, mock_find_checkout, mock_prep
    ):
        """Verify merge_shards merges subdirs via rel path and emits JSON."""
        ns = argparse.Namespace
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            mock_find_checkout.return_value = tmp
            shards_dir = tmp / "shards"
            (shards_dir / "sub").mkdir(parents=True)
            for bad_dir in (tmp / "missing", shards_dir):
                with mock.patch("sys.stderr", io.StringIO()):
                    self.assertEqual(
                        firmware_builder.merge_shards(
                            ns(merge_dir=str(bad_dir))
                        ),
                        1,
                    )

            shards = (
                (
                    "shard1.tbz2",
                    "TN:\nSF:/a.c\nDA:1,1\nDA:2,0\nLF:2\nLH:1\nend_of_record\n",
                ),
                (
                    "sub/coverage.tbz2",
                    "TN:\nSF:/a.c\nDA:2,2\nLF:1\nLH:1\nend_of_record\n",
                ),
            )
            for name, lcov_txt in shards:
                src = tmp / "lcov.info"
                src.write_text(lcov_txt, encoding="utf-8")
                with tarfile.open(shards_dir / name, "w:bz2") as tf:
                    tf.add(src, arcname="lcov.info")
            (shards_dir / "empty.info").write_text("", encoding="utf-8")
            (shards_dir / "coverage.tbz2").write_bytes(b"stale-ignored")

            stdout_buf = io.StringIO()
            prev_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with (
                    mock.patch("sys.stdout", stdout_buf),
                    mock.patch("sys.stderr", io.StringIO()),
                ):
                    self.assertEqual(
                        firmware_builder.main(
                            ["merge-shards", "--merge-dir", "shards"]
                        ),
                        0,
                    )
            finally:
                os.chdir(prev_cwd)
            mock_prep.assert_not_called()
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(
                payload["metrics"]["value"][0]["coveragePercent"], 100.0
            )

            (shards_dir / "corrupt.tbz2").write_bytes(b"not-a-valid-bz2")
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(
                    firmware_builder.merge_shards(
                        ns(merge_dir=str(shards_dir), cpus=2)
                    ),
                    1,
                )

    def test_log_cmd_quotes_cwd_env_and_args(self):
        """Verify log_cmd emits a single quoted line including cwd spaces."""
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            firmware_builder.log_cmd(
                ["echo", "a b"], env={"K": "v 1"}, cwd="/tmp/dir name"
            )
        self.assertEqual(
            buf.getvalue(), "cd '/tmp/dir name'; env K='v 1' echo 'a b'\n"
        )

    def test_file_lock_contention_cloexec_and_nofollow(self):
        """Verify file_lock flock, FD_CLOEXEC, unlock, and O_NOFOLLOW."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            lock_path = tmp / "setup_board.lock"
            opened_flags = []
            orig_open = os.open

            def spy_open(path, flags, mode=0o777):
                fd = orig_open(path, flags, mode)
                opened_flags.append(fcntl.fcntl(fd, fcntl.F_GETFD))
                return fd

            with mock.patch("firmware_builder.os.open", side_effect=spy_open):
                with firmware_builder.file_lock(str(lock_path)):
                    with open(lock_path, "r+", encoding="utf-8") as probe:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(
                                probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                            )
            self.assertTrue(opened_flags[0] & fcntl.FD_CLOEXEC)

            with self.assertRaises(RuntimeError):
                with firmware_builder.file_lock(str(lock_path)):
                    raise RuntimeError("boom")
            with open(lock_path, "r+", encoding="utf-8") as probe:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe.fileno(), fcntl.LOCK_UN)

            sym = tmp / "sym.lock"
            sym.symlink_to(lock_path)
            with self.assertRaises(OSError):
                with firmware_builder.file_lock(str(sym)):
                    pass

    def test_build_locks_setup_board_and_caps_preset_makeopts(self):
        """Verify build() locks setup_board and overrides preset MAKEOPTS."""
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = os.path.join(tmpdir, "build.lock")
            barrier = threading.Barrier(2, timeout=5)

            def fake_run(cmd, **kwargs):
                if cmd[0] == "setup_board":
                    with open(lock_path, "r+", encoding="utf-8") as probe:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(
                                probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                            )
                    return subprocess.CompletedProcess(cmd, 0)
                self.assertEqual(kwargs["env"]["MAKEOPTS"], "-j4 -l4")
                self.assertNotIn("EMERGE_DEFAULT_OPTS", kwargs["env"])
                barrier.wait()
                if "--build-target=skyrim" in cmd:
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0)

            opts = argparse.Namespace(firmware_targets="brya,skyrim", cpus=4)
            with (
                mock.patch.dict(
                    os.environ,
                    {"MAKEOPTS": "-j32"},
                    clear=True,
                ),
                mock.patch("firmware_builder.SETUP_BOARD_LOCK_FILE", lock_path),
            ):
                with mock.patch("firmware_builder.subprocess.run", fake_run):
                    self.assertEqual(firmware_builder.build(opts), 1)
                with mock.patch("firmware_builder.subprocess.run") as mock_ok:
                    opts0 = argparse.Namespace(firmware_targets="brya", cpus=0)
                    self.assertEqual(firmware_builder.build(opts0), 0)
                    self.assertEqual(
                        mock_ok.call_args.kwargs["env"]["MAKEOPTS"], "-j1 -l1"
                    )
                    self.assertNotIn(
                        "EMERGE_DEFAULT_OPTS", mock_ok.call_args.kwargs["env"]
                    )

    def test_test_pipelines_locked_build_packages_and_parallel_tests(self):
        """Verify test() locks build-packages and runs unit tests parallel."""
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = os.path.join(tmpdir, "test.lock")
            barrier = threading.Barrier(2, timeout=5)

            def fake_run(cmd, **kwargs):
                if cmd[:2] == ["cros", "build-packages"]:
                    with open(lock_path, "r+", encoding="utf-8") as probe:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(
                                probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                            )
                    self.assertIn("-j4", cmd)
                    self.assertIn("--no-withrevdeps", cmd)
                    self.assertIn("--no-eclean", cmd)
                    self.assertNotIn("--no-workon", cmd)
                    self.assertEqual(
                        "--skip-setup-board" in cmd, "atria" in cmd
                    )
                    self.assertEqual(kwargs["env"]["MAKEOPTS"], "-j4 -l4")
                    self.assertNotIn("EMERGE_DEFAULT_OPTS", kwargs["env"])
                    self.assertEqual(
                        kwargs["env"]["CROS_CLEAN_OUTDATED_PKGS"], "0"
                    )
                elif cmd[0] == "cros_run_unit_tests" and "--board" in cmd:
                    self.assertIn("-j4", cmd)
                    barrier.wait()
                return subprocess.CompletedProcess(cmd, 0)

            opts = argparse.Namespace(firmware_targets="atria,bluey", cpus="4")
            with (
                mock.patch.dict(
                    os.environ,
                    {"MAKEOPTS": "-j32", "LUCI_CONTEXT": ""},
                    clear=True,
                ),
                mock.patch("firmware_builder.SETUP_BOARD_LOCK_FILE", lock_path),
                mock.patch("firmware_builder.subprocess.run", fake_run),
                mock.patch(
                    "firmware_builder.os.path.isdir",
                    side_effect=lambda path: path == "/build/atria",
                ),
                mock.patch(
                    "firmware_builder.ui_rointerop.run_ui_rointerop_tests",
                    return_value=0,
                ) as mock_ui_rointerop,
            ):
                self.assertEqual(firmware_builder.test(opts), 0)
            mock_ui_rointerop.assert_called_once_with(
                firmware_targets=["atria", "bluey"],
                checkout_root=firmware_builder.ROOT_DIR,
                cpus=4,
                warn_only=True,
            )

    def test_parallel_worker_config_load_aware_shared_jobs_b598062831(self):
        """Regression test (b/598062831): avoid static -j2 and preserve env."""
        targets = ",".join(f"b{i}" for i in range(11))
        opts = argparse.Namespace(firmware_targets=targets, cpus=32)
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.dict(os.environ, {"MAKEOPTS": "-j64"}, clear=True),
            mock.patch(
                "firmware_builder.SETUP_BOARD_LOCK_FILE",
                os.path.join(tmpdir, "build.lock"),
            ),
            mock.patch("firmware_builder.subprocess.run") as mock_run,
        ):
            self.assertEqual(firmware_builder.build(opts), 0)
            ap_calls = [
                call
                for call in mock_run.call_args_list
                if call.args[0][:3] == ["cros", "ap", "build"]
            ]
            self.assertEqual(len(ap_calls), 11)
            for call in ap_calls:
                call_env = call.kwargs["env"]
                self.assertEqual(call_env["MAKEOPTS"], "-j32 -l32")
                self.assertNotIn("EMERGE_DEFAULT_OPTS", call_env)

    def test_test_runs_single_board_on_postsubmit_b598062831(self):
        """Regression test (b/598062831): run 1 board's tests on postsubmit."""
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = os.path.join(tmpdir, "setup_board.lock")
            ps_ctx = pathlib.Path(tmpdir) / "postsubmit_ctx.json"
            ps_ctx.write_text(
                json.dumps({"realm": {"name": "chromeos:postsubmit"}}),
                encoding="utf-8",
            )
            cq_ctx = pathlib.Path(tmpdir) / "cq_ctx.json"
            cq_ctx.write_text(
                json.dumps({"realm": {"name": "chromeos:cq"}}),
                encoding="utf-8",
            )
            bad_ctx = pathlib.Path(tmpdir) / "bad_ctx.json"
            bad_ctx.write_text("{not-json", encoding="utf-8")
            list_ctx = pathlib.Path(tmpdir) / "list_ctx.json"
            list_ctx.write_text("[]", encoding="utf-8")
            null_realm_ctx = pathlib.Path(tmpdir) / "null_realm_ctx.json"
            null_realm_ctx.write_text(
                json.dumps({"realm": None}), encoding="utf-8"
            )
            missing_ctx = pathlib.Path(tmpdir) / "missing.json"

            opts = argparse.Namespace(firmware_targets="atria,brya", cpus=4)
            with (
                mock.patch("firmware_builder.SETUP_BOARD_LOCK_FILE", lock_path),
                mock.patch.dict(
                    os.environ, {"LUCI_CONTEXT": str(ps_ctx)}, clear=True
                ),
                mock.patch("firmware_builder.subprocess.run") as mock_run,
                mock.patch(
                    "firmware_builder.ui_rointerop.run_ui_rointerop_tests",
                    return_value=0,
                ) as mock_ui,
            ):
                self.assertEqual(firmware_builder.test(opts), 0)
                cmds = [c.args[0] for c in mock_run.call_args_list]
                self.assertEqual(len(cmds), 3)
                self.assertIn("--host", cmds[0])
                self.assertEqual(
                    cmds[1][:5],
                    ["cros", "build-packages", "-v", "--board", "atria"],
                )
                self.assertEqual(cmds[2][0], "cros_run_unit_tests")
                self.assertIn("atria", cmds[2])
                self.assertFalse(any("brya" in c for c in cmds))
                mock_ui.assert_called_once_with(
                    firmware_targets=["atria", "brya"],
                    checkout_root=firmware_builder.ROOT_DIR,
                    cpus=4,
                    warn_only=True,
                )

            # CQ and malformed/missing LUCI_CONTEXT must test all boards.
            for ctx_env, expect_warning in (
                ({"LUCI_CONTEXT": str(cq_ctx)}, False),
                ({"LUCI_CONTEXT": str(bad_ctx)}, True),
                ({"LUCI_CONTEXT": str(list_ctx)}, False),
                ({"LUCI_CONTEXT": str(null_realm_ctx)}, False),
                ({"LUCI_CONTEXT": str(missing_ctx)}, True),
            ):
                with (
                    self.subTest(ctx_env=ctx_env),
                    mock.patch(
                        "firmware_builder.SETUP_BOARD_LOCK_FILE", lock_path
                    ),
                    mock.patch.dict(os.environ, ctx_env, clear=True),
                    mock.patch("firmware_builder.subprocess.run") as mock_run,
                    mock.patch(
                        "firmware_builder.ui_rointerop.run_ui_rointerop_tests",
                        return_value=0,
                    ),
                ):
                    if expect_warning:
                        with self.assertLogs(level="WARNING") as cm:
                            self.assertEqual(firmware_builder.test(opts), 0)
                        self.assertTrue(
                            any(
                                "Failed to read LUCI_CONTEXT" in m
                                for m in cm.output
                            )
                        )
                    else:
                        self.assertEqual(firmware_builder.test(opts), 0)
                    cmds = [c.args[0] for c in mock_run.call_args_list]
                    tested = [
                        c[c.index("--board") + 1]
                        for c in cmds
                        if c[0] == "cros_run_unit_tests" and "--board" in c
                    ]
                    self.assertEqual(sorted(tested), ["atria", "brya"])

            # Code-coverage builds on postsubmit must still collect LCOV.
            cov_opts = argparse.Namespace(
                firmware_targets="brya", code_coverage=True, cpus=4
            )
            fake_info = pathlib.Path(tmpdir) / "lcov.info"
            fake_info.write_text("LF:10\nLH:8\n", encoding="utf-8")
            with (
                mock.patch.dict(
                    os.environ, {"LUCI_CONTEXT": str(ps_ctx)}, clear=True
                ),
                mock.patch(
                    "firmware_builder.repository_prep.find_checkout",
                    return_value=pathlib.Path(tmpdir),
                ),
                mock.patch(
                    "firmware_builder.collect_ap_lcov", return_value=fake_info
                ) as mock_lcov,
            ):
                self.assertEqual(firmware_builder.test(cov_opts), 0)
                mock_lcov.assert_called_once()

    def test_test_build_packages_failure_releases_lock(self):
        """Verify failed build-packages unlocks so other targets complete."""
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_path = os.path.join(tmpdir, "fail.lock")
            tested_boards = []

            def fake_run(cmd, **kwargs):
                del kwargs
                if cmd[:2] == ["cros", "build-packages"] and "brya" in cmd:
                    raise subprocess.CalledProcessError(1, cmd)
                if cmd[0] == "cros_run_unit_tests" and "--board" in cmd:
                    tested_boards.append(cmd[cmd.index("--board") + 1])
                return subprocess.CompletedProcess(cmd, 0)

            opts = argparse.Namespace(firmware_targets="brya,skyrim", cpus=2)
            with (
                mock.patch("firmware_builder.SETUP_BOARD_LOCK_FILE", lock_path),
                mock.patch("firmware_builder.subprocess.run", fake_run),
                mock.patch(
                    "firmware_builder.ui_rointerop.run_ui_rointerop_tests",
                    return_value=0,
                ) as mock_ui_rointerop,
            ):
                self.assertEqual(firmware_builder.test(opts), 1)
            self.assertEqual(tested_boards, ["skyrim"])
            mock_ui_rointerop.assert_not_called()

    def test_collect_ap_lcov_all_components_and_empty_checkout(self):
        """Verify collect_ap_lcov merges all 4 components and empty trees."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            self.assertIsNone(
                firmware_builder.collect_ap_lcov(
                    tmp / "empty", tmp / "empty_work", cpus=2
                )
            )

            root = tmp / "checkout"
            work = tmp / "work"
            cb_dir = root / "src/third_party/coreboot"
            lp_dir = cb_dir / "payloads/libpayload"
            dc_dir = root / "src/platform/depthcharge"
            vb_dir = root / "src/platform/vboot_reference"
            ec_inc = root / "src/platform/ec/include"
            for comp_dir in (cb_dir, lp_dir, dc_dir, vb_dir):
                comp_dir.mkdir(parents=True)
                (comp_dir / "Makefile").write_text("# mk\n", encoding="utf-8")
                (comp_dir / "src.c").write_text("int x;\n", encoding="utf-8")
            for test_parent in (cb_dir, lp_dir):
                (test_parent / "tests").mkdir()
                (test_parent / "tests/Makefile.mk").write_text(
                    "# mk\n", encoding="utf-8"
                )
            ec_inc.mkdir(parents=True)

            lcov_sample = "TN:\nSF:src.c\nDA:1,2\nLF:1\nLH:1\nend_of_record\n"

            def fake_make(cmd, **kwargs):
                del kwargs
                if cmd[0] == "lcov":
                    raise FileNotFoundError()
                target = cmd[-1]
                src_arg = cmd[2]
                if src_arg == str(vb_dir) and target == "coverage":
                    out = work / "vboot/coverage.info"
                elif src_arg == str(dc_dir) and target == "coverage-report":
                    self.assertIn(f"EC_HEADERS={ec_inc}", cmd)
                    out = work / "depthcharge/coverage/tests.info"
                elif src_arg == str(lp_dir) and target == "coverage-report":
                    out = work / "libpayload/coverage/tests.info"
                elif src_arg == str(cb_dir) and target == "coverage-report":
                    out = work / "coreboot/coverage/tests.info"
                else:
                    return subprocess.CompletedProcess(cmd, 0)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(lcov_sample, encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch("firmware_builder.log_cmd"),
                mock.patch("firmware_builder.subprocess.run", fake_make),
            ):
                merged = firmware_builder.collect_ap_lcov(root, work, cpus=2)
            self.assertEqual(merged, work / "lcov.info")
            self.assertEqual(
                firmware_builder.parse_lcov_coverage(merged), (4, 4)
            )

    def test_bundle_packages_tarballs_logs_and_configs(self):
        """Verify bundle packs firmware, per-model images, logs, and configs."""
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            bundle_dir = tmp / "out_bundle"
            meta_file = tmp / "meta.json"
            fw_dir = tmp / "build/brya/firmware"
            fw_dir.mkdir(parents=True)
            (fw_dir / "image-karis.bin").write_bytes(b"rom")
            (fw_dir / "image-karis.serial.bin").write_bytes(b"serial")
            (fw_dir / "image-karis.coreboot.config").write_text(
                "CONFIG_BOARD=y\n", encoding="utf-8"
            )
            (fw_dir / "private-directories").write_text("x", encoding="utf-8")

            real_path = pathlib.Path
            tar_cmds = []

            def fake_path(*args):
                if args == ("/build",):
                    return tmp / "build"
                return real_path(*args)

            def fake_run(cmd, **kwargs):
                tar_cmds.append((cmd, kwargs.get("cwd")))
                return subprocess.CompletedProcess(cmd, 0)

            opts = argparse.Namespace(
                firmware_targets="brya",
                output_dir=str(bundle_dir),
                metadata=str(meta_file),
                bcs_version="",
            )
            with (
                mock.patch(
                    "firmware_builder.pathlib.Path", side_effect=fake_path
                ),
                mock.patch("firmware_builder.subprocess.run", fake_run),
                mock.patch("firmware_builder.log_cmd"),
                mock.patch(
                    "firmware_builder.repository_prep.find_checkout",
                    return_value=tmp,
                ),
                mock.patch(
                    "firmware_builder.chromeos_version.VersionInfo.from_repo",
                    return_value=mock.Mock(
                        VersionString=mock.Mock(return_value="16000.1.0")
                    ),
                ),
                mock.patch("firmware_builder.chroot_lib.Chroot"),
                mock.patch("firmware_builder.sysroot_lib.Sysroot"),
                mock.patch(
                    "firmware_builder.artifacts.BundleEBuildLogsTarball",
                    return_value="ebuild_logs.tar.xz",
                ),
            ):
                self.assertEqual(firmware_builder.bundle(opts), 0)

            self.assertEqual(len(tar_cmds), 2)
            self.assertNotIn(real_path("private-directories"), tar_cmds[0][0])
            self.assertTrue(
                (bundle_dir / "configs/karis/coreboot.config").is_file()
            )
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            names = [obj["fileName"] for obj in meta["objects"]]
            self.assertEqual(
                names,
                [
                    "brya/firmware_from_source.tar.bz2",
                    "brya/ebuild_logs.tar.xz",
                    "karis.16000.1.0.tar.bz2",
                    "configs/karis/coreboot.config",
                ],
            )

            # Verify log-helper failure does not abort unversioned bundling.
            with (
                mock.patch(
                    "firmware_builder.pathlib.Path", side_effect=fake_path
                ),
                mock.patch("firmware_builder.subprocess.run", fake_run),
                mock.patch("firmware_builder.log_cmd"),
                mock.patch("firmware_builder.get_version", return_value=None),
                mock.patch(
                    "firmware_builder.chroot_lib.Chroot",
                    side_effect=RuntimeError("no chroot"),
                ),
            ):
                self.assertEqual(firmware_builder.bundle(opts), 0)
            meta_unver = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertIn(
                "karis.tar.bz2",
                [obj["fileName"] for obj in meta_unver["objects"]],
            )

    def test_main_dispatch_and_checkout_preparation(self):
        """Verify main() handles missing func, bundle, and build paths."""
        with (
            mock.patch(
                "firmware_builder.parse_args",
                return_value=argparse.Namespace(),
            ),
            mock.patch("sys.stdout", io.StringIO()),
        ):
            self.assertEqual(firmware_builder.main(["build"]), -1)

        bundle_fn = mock.Mock(__name__="bundle", return_value=0)
        with (
            mock.patch(
                "firmware_builder.parse_args",
                return_value=argparse.Namespace(func=bundle_fn),
            ),
            mock.patch(
                "firmware_builder.repository_prep.find_checkout"
            ) as mock_find,
        ):
            self.assertEqual(firmware_builder.main(["bundle"]), 0)
            bundle_fn.assert_called_once()
            mock_find.assert_not_called()

        build_fn = mock.Mock(__name__="build", return_value=0)
        with (
            mock.patch(
                "firmware_builder.parse_args",
                return_value=argparse.Namespace(func=build_fn),
            ),
            mock.patch(
                "firmware_builder.repository_prep.find_checkout",
                side_effect=FileNotFoundError,
            ),
        ):
            self.assertEqual(firmware_builder.main(["build"]), 0)
            self.assertEqual(build_fn.call_count, 1)

        with (
            mock.patch(
                "firmware_builder.parse_args",
                return_value=argparse.Namespace(func=build_fn),
            ),
            mock.patch(
                "firmware_builder.repository_prep.find_checkout",
                return_value=pathlib.Path("/tmp"),
            ),
            mock.patch(
                "firmware_builder.repository_prep.prepared_workspace"
            ) as mock_prep,
        ):
            self.assertEqual(firmware_builder.main(["build"]), 0)
            mock_prep.assert_called_once()
            self.assertEqual(build_fn.call_count, 2)


if __name__ == "__main__":
    unittest.main()
