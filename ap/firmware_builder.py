#!/usr/bin/env python3
# Copyright 2024 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Build and bundle an individual AP image.

This is the entry point for the AP firmware recipe.
It gets invoked by chromite/api/controller/firmware.py.
"""

import argparse
import glob
import logging
import multiprocessing
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys

# pylint: disable=import-error
from google.protobuf import json_format
import repository_prep
import ui_rointerop

# pylint: disable=wrong-import-order
from chromite.api.gen_sdk.chromite.api import firmware_pb2
from chromite.lib import chromeos_version
from chromite.lib import chroot_lib
from chromite.lib import sysroot_lib
from chromite.service import artifacts


DEFAULT_BUNDLE_DIRECTORY = "/tmp/artifact_bundles"
DEFAULT_BUNDLE_METADATA_FILE = "/tmp/artifact_bundle_metadata"

ROOT_DIR = pathlib.Path(__file__).resolve().parents[4]

# The config files that chromeos-bootimage installs alongside image-<model>.bin.
IMAGE_CONFIG_KINDS = (
    "coreboot",
    "depthcharge",
    "libpayload",
)


def build(_opts):
    """Builds one AP firmware targets.

    Reads FW_NAME from the adjacent firmware_target script,
    and builds that firmware.
    """
    env = get_build_env(_opts)

    firmware_targets = get_sharded_targets(_opts, env)

    for build_target in firmware_targets:
        cmd = [
            "setup_board",
            "-b",
            build_target,
            "--force",
        ]
        log_cmd(cmd, env=env)
        subprocess.run(
            cmd,
            env=env,
            check=True,
        )

    failed_targets = []
    for build_target in firmware_targets:
        cmd = [
            "cros",
            "ap",
            "build",
            f"--build-target={build_target}",
        ]
        log_cmd(cmd, env=env)
        try:
            subprocess.run(
                cmd,
                env=env,
                check=True,
            )
        except subprocess.CalledProcessError as e:
            print(e)
            failed_targets.append(build_target)
    if failed_targets:
        print(f"Some targets failed: {failed_targets}")
        return 1
    return 0


BOARD_BUILD_PACKAGES = (
    "chromeos-base/ec-utils",
    "chromeos-base/vboot_reference",
    "sys-boot/chromeos-bootimage",
    "sys-boot/coreboot",
    "sys-boot/depthcharge",
    "sys-boot/libpayload",
)

BOARD_TEST_PACKAGES = (
    "chromeos-base/vboot_reference",
    "sys-boot/coreboot",
    "sys-boot/depthcharge",
    "sys-boot/libpayload",
)

HOST_TEST_PACKAGES = (
    "chromeos-base/vboot_reference",
    "sys-apps/coreboot-utils",
)


def get_build_env(opts: argparse.Namespace) -> dict[str, str]:
    """Returns env dict preserving existing USE flags and adding avb."""
    env = os.environ.copy()
    if getattr(opts, "avb_enabled", False):
        use_flags = [
            flag
            for flag in env.get("USE", "").split()
            if flag not in ("avb", "-avb")
        ]
        use_flags.append("avb")
        env["USE"] = " ".join(use_flags)
    return env


def get_shard_info(opts=None, env=None):
    """Extract 1-based (shard_index, shard_count) from opts or USE env."""
    shard_index = getattr(opts, "shard_index", None)
    shard_count = getattr(opts, "shard_count", None)
    target_env = env if env is not None else os.environ

    if shard_index is None:
        raw_idx = target_env.get("FIRMWARE_SHARD_INDEX")
        if raw_idx and raw_idx.isdigit() and int(raw_idx) > 0:
            shard_index = int(raw_idx)
    if shard_count is None:
        raw_cnt = target_env.get("FIRMWARE_SHARD_COUNT")
        if raw_cnt and raw_cnt.isdigit() and int(raw_cnt) > 0:
            shard_count = int(raw_cnt)

    for flag in target_env.get("USE", "").split():
        if shard_index is None:
            m = re.match(r"^(?:firmware_)?shard_index_(\d+)$", flag)
            if m and int(m.group(1)) > 0:
                shard_index = int(m.group(1))
        if shard_count is None:
            m = re.match(r"^(?:firmware_)?shard_count_(\d+)$", flag)
            if m and int(m.group(1)) > 0:
                shard_count = int(m.group(1))
    return shard_index, shard_count


def get_sharded_targets(opts, env=None):
    """Splits opts.firmware_targets on ',' and returns this shard's slice."""
    raw_targets = getattr(opts, "firmware_targets", "") or ""
    targets = [t.strip() for t in raw_targets.split(",") if t.strip()]
    shard_index, shard_count = get_shard_info(opts, env)
    if shard_count is not None or shard_index is not None:
        if (
            not shard_count
            or not shard_index
            or shard_count < 1
            or shard_index < 1
            or shard_index > shard_count
        ):
            raise ValueError(
                f"Invalid shard_index {shard_index} for count {shard_count}"
            )
        return targets[(shard_index - 1) :: shard_count]
    return targets


def log_cmd(cmd, env=None, cwd=None):
    """Log subprocess command."""
    if cwd:
        print(f"cd {cwd};", end=" ")
    if env is not None:
        print("env", end=" ")
        [  # pylint:disable=expression-not-assigned
            print(key + "=" + shlex.quote(str(value)), end=" ")
            for key, value in env.items()
        ]
    print(" ".join(shlex.quote(str(x)) for x in cmd))
    sys.stdout.flush()


def get_version():
    """Determine the current chroot version."""
    ver = chromeos_version.VersionInfo.from_repo(
        source_repo=repository_prep.find_checkout()
    )
    if ver:
        return ver.VersionString()
    return None


def test(opts: argparse.Namespace) -> int:
    """Runs all of the unit tests for AP firmware.

    Args:
        opts: Parsed command-line arguments from ``parse_args``.

    Returns:
        Exit status code (``0`` on success).
    """
    env = get_build_env(opts)
    firmware_targets = get_sharded_targets(opts, env)
    shard_index, _ = get_shard_info(opts, env)
    if shard_index in (None, 1):
        host_cmd = [
            "cros_run_unit_tests",
            "--emerge-verbose",
            "--host",
            "--packages",
            " ".join(HOST_TEST_PACKAGES),
            "--filter-only-cros-workon",
            "--no-testable-packages-ok",
        ]
        log_cmd(host_cmd, env=env)
        subprocess.run(host_cmd, check=True, env=env, stdin=subprocess.DEVNULL)
    if not firmware_targets:
        return 0
    for build_target in firmware_targets:
        cmd = [
            "cros",
            "build-packages",
            "-v",
            "--board",
            build_target,
            *BOARD_BUILD_PACKAGES,
        ]
        log_cmd(cmd, env=env)
        subprocess.run(cmd, env=env, check=True)
        cmd = [
            "cros_run_unit_tests",
            "--emerge-verbose",
            "--board",
            build_target,
            "--packages",
            " ".join(BOARD_TEST_PACKAGES),
            "--filter-only-cros-workon",
            "--no-testable-packages-ok",
        ]
        log_cmd(cmd, env=env)
        subprocess.run(cmd, check=True, env=env, stdin=subprocess.DEVNULL)
    return ui_rointerop.run_ui_rointerop_tests(
        firmware_targets=firmware_targets,
        checkout_root=ROOT_DIR,
        cpus=max(
            1, int(getattr(opts, "cpus", None) or multiprocessing.cpu_count())
        ),
        warn_only=True,
    )


def get_bundle_dir(opts):
    """Get the directory for the bundle from opts or use the default.

    Also create the directory if it doesn't exist.
    """
    if opts.output_dir:
        bundle_dir = opts.output_dir
    else:
        bundle_dir = DEFAULT_BUNDLE_DIRECTORY
    bundle_dir = pathlib.Path(bundle_dir)
    if not os.path.isdir(bundle_dir):
        os.mkdir(bundle_dir)
    return bundle_dir


def write_metadata(opts, info):
    """Write the metadata about the bundle."""
    bundle_metadata_file = (
        opts.metadata if opts.metadata else DEFAULT_BUNDLE_METADATA_FILE
    )
    with open(bundle_metadata_file, "w", encoding="utf-8") as file:
        file.write(json_format.MessageToJson(info))


def export_configs(artifacts_dir, model, bundle_dir):
    """Copies the configs that an AP image was built with into the bundle.

    Args:
        artifacts_dir: The /build/<target>/firmware directory.
        model: The model of the image.
        bundle_dir: The directory of the bundle.

    Returns:
        A list of (file name relative to bundle_dir, kind) tuples.
    """
    exports = []
    for kind in IMAGE_CONFIG_KINDS:
        src = pathlib.Path(artifacts_dir) / f"image-{model}.{kind}.config"
        if not src.is_file():
            continue
        file_name = f"configs/{model}/{kind}.config"
        dest = pathlib.Path(bundle_dir) / file_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        exports.append((file_name, kind))
    return exports


def bundle(opts: argparse.Namespace) -> int:
    """Bundles the artifacts from each target into its own tarball."""
    fw_types = (
        firmware_pb2.FirmwareArtifactInfo.TarballInfo.FirmwareType  # pylint: disable=no-member
    )
    info = firmware_pb2.FirmwareArtifactInfo()  # pylint: disable=no-member
    info.bcs_version_info.version_string = opts.bcs_version
    version = opts.bcs_version or get_version()
    bundle_dir = get_bundle_dir(opts)
    firmware_targets = get_sharded_targets(opts)
    for build_target in firmware_targets:
        tarball_dir = os.path.join(bundle_dir, build_target)
        if not os.path.isdir(tarball_dir):
            os.mkdir(tarball_dir)
        tarball_name = "firmware_from_source.tar.bz2"
        tarball_path = os.path.join(tarball_dir, tarball_name)
        artifacts_dir = pathlib.Path("/build") / build_target / "firmware"

        # Only package firmware if it exists and has files
        if artifacts_dir.is_dir():
            files_to_pack = [
                x.relative_to(artifacts_dir)
                for x in artifacts_dir.glob("*")
                if not x.name
                in (
                    "private-directories",
                    "coreboot-private",
                    "cbfs-ro-compress",
                    "cbfs-rw-compress-override",
                )
            ]
            if files_to_pack:
                cmd = [
                    "tar",
                    "cvfj",
                    tarball_path,
                    "--exclude=*.d",
                    "--exclude=*.o",
                    "--exclude=libpayload*",
                    "--exclude=zephyr*",
                    "--exclude=ec.*",
                    "--exclude=component_manifest.json",
                    "--exclude=second_loader_fw.bin",
                    "--exclude=npcx_monitor.bin",
                    "--exclude=libsharedobjs*",
                    "--exclude=ish_fw.bin",
                    "--exclude=database.bin",
                    "--exclude=tokens.bin",
                ]
                cmd.extend(files_to_pack)
                log_cmd(cmd, cwd=artifacts_dir)
                subprocess.run(
                    cmd,
                    check=True,
                    cwd=artifacts_dir,
                )

                meta = info.objects.add()
                meta.file_name = f"{build_target}/{tarball_name}"
                meta.tarball_info.type = fw_types.MAIN
                meta.tarball_info.firmware_image_name = build_target
                meta.tarball_info.board.append(build_target)

        # Collect and bundle ebuild logs using chromite helper
        try:
            chroot = chroot_lib.Chroot()
            sysroot = sysroot_lib.Sysroot(f"/build/{build_target}")

            logs_tarball_name = artifacts.BundleEBuildLogsTarball(
                chroot, sysroot, tarball_dir
            )

            if logs_tarball_name:
                # Register the logs tarball in metadata
                meta = info.objects.add()
                meta.file_name = f"{build_target}/{logs_tarball_name}"
                meta.tarball_info.type = fw_types.MAIN
                meta.tarball_info.board.append(build_target)
        except Exception as e:
            # Don't let log collection failure crash the bundler
            print(f"Failed to collect ebuild logs using helper: {e}")

        pattern = os.path.join(artifacts_dir, "image-*.bin")
        matched_files = glob.glob(pattern)
        for filepath in matched_files:
            filename = os.path.basename(filepath)
            if filename.count(".") != 1:
                continue
            match = re.search(r"^image-(.*)\.bin$", filename)
            if not match:
                continue
            model = match.group(1)
            # karis.15709.192.0.tar.bz2
            if version:
                tarball_name = f"{model}.{version}.tar.bz2"
            else:
                tarball_name = f"{model}.tar.bz2"
            # Package the bin file
            tarball_path = bundle_dir.joinpath(tarball_name)
            cmd = [
                "tar",
                "cvfj",
                tarball_path,
                filename,
            ]
            subprocess.run(
                cmd,
                check=True,
                cwd=artifacts_dir,
            )
            meta = info.objects.add()
            meta.file_name = tarball_name
            meta.tarball_info.type = fw_types.MAIN
            meta.tarball_info.board.append(build_target)
            # Export the config files as they are, next to the tarballs.
            for file_name, kind in export_configs(
                artifacts_dir, model, bundle_dir
            ):
                meta = info.objects.add()
                meta.file_name = file_name
                meta.config_info.board.append(build_target)
                meta.config_info.target = model
                meta.config_info.kind = kind
    write_metadata(opts, info)
    return 0


def parse_args(args):
    """Parse all command line args and return opts dict."""
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument(
        "--cpus",
        default=multiprocessing.cpu_count(),
        help="The number of cores to use.",
    )

    parser.add_argument(
        "--firmware-targets",
        required=False,
        default="",
        help="Comma-separated list of firmware targets (~boards).",
    )

    parser.add_argument(
        "--metrics",
        dest="metrics",
        required=True,
        help="File to write the json-encoded MetricsList proto message.",
    )

    parser.add_argument(
        "--metadata",
        required=False,
        help="Full file pathname to write build artifact metadata in.",
    )

    parser.add_argument(
        "--output-dir",
        required=False,
        help="Full directory pathname to bundle build artifacts in.",
    )

    parser.add_argument(
        "--bcs-version",
        dest="bcs_version",
        default="",
        required=False,
        help="BCS version to include in metadata.",
    )

    parser.add_argument(
        "--avb-enabled",
        dest="avb_enabled",
        required=False,
        action="store_true",
        help='Build with the USE="avb".',
    )

    parser.add_argument(
        "--patches-dir",
        dest="patches_dirs",
        action="append",
        type=pathlib.Path,
        required=False,
        help="Directory containing patches to apply. Can be specified multiple "
        "times. Defaults to upstream_overrides/patches and ec-private/patches.",
    )

    parser.add_argument(
        "--src-override-dir",
        dest="src_override_dirs",
        action="append",
        type=pathlib.Path,
        required=False,
        help="Directory containing source overrides to copy. Can be specified "
        "multiple times. Defaults to upstream_overrides/src-override and "
        "ec-private/src-override.",
    )

    parser.add_argument(
        "--shard-index",
        type=int,
        default=None,
        help="1-based index of this build/test shard.",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        default=None,
        help="Total number of build/test shards.",
    )

    sub_cmds = parser.add_subparsers(required=True)

    build_cmd = sub_cmds.add_parser("build", help="Builds all firmware targets")
    build_cmd.set_defaults(func=build)

    test_cmd = sub_cmds.add_parser("test", help="Runs all firmware unit tests")
    test_cmd.set_defaults(func=test)

    test_cmd = sub_cmds.add_parser("bundle", help="Create an artifact tarball.")
    test_cmd.set_defaults(func=bundle)

    return parser.parse_args(args)


def main(args):
    opts = parse_args(args)

    if not hasattr(opts, "func"):
        print("Must select a valid sub command!")
        return -1

    if getattr(opts.func, "__name__", "") == "bundle":
        return opts.func(opts)

    logging.basicConfig(level=logging.INFO)
    try:
        repository_prep.find_checkout()
    except FileNotFoundError:
        return opts.func(opts)

    # AP builds invoke Portage cros-workon against the host checkout in-place;
    # prepared_workspace omits ec_dir so CodebasePreparer restores on exit.
    with repository_prep.prepared_workspace(opts):
        return opts.func(opts)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
