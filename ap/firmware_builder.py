#!/usr/bin/env python3
# Copyright 2024 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Build and bundle an individual AP image.

This is the entry point for the AP firmware recipe.
It gets invoked by chromite/api/controller/firmware.py.
"""

import argparse
import collections
from collections.abc import Mapping
import concurrent.futures
import contextlib
import fcntl
import glob
import json
import logging
import multiprocessing
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import types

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
SETUP_BOARD_LOCK_FILE = os.path.join(
    tempfile.gettempdir(), f"setup_board_{os.getuid()}.lock"
)

ROOT_DIR = pathlib.Path(__file__).resolve().parents[4]

# The config files that chromeos-bootimage installs alongside image-<model>.bin.
IMAGE_CONFIG_KINDS = (
    "coreboot",
    "depthcharge",
    "libpayload",
)


@contextlib.contextmanager
def file_lock(lock_file_path=None):
    """Acquire an exclusive advisory file lock on lock_file_path."""
    if lock_file_path is None:
        lock_file_path = SETUP_BOARD_LOCK_FILE
    fd = os.open(
        lock_file_path,
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _parallel_worker_config(opts, num_targets, env):
    """Return (max_workers, jobs, worker_env) for load-aware parallel runs."""
    cpus = _get_cpu_count(opts)
    max_workers = min(num_targets, cpus)
    worker_env = env.copy()
    # Do not set EMERGE_DEFAULT_OPTS here: overriding it in the environment
    # drops --with-bdepends=n from make.conf.generic-target and causes emerge
    # to write BDEPEND packages into the read-only host chroot /var/db/pkg.
    worker_env["MAKEOPTS"] = f"-j{cpus} -l{cpus}"
    return max_workers, cpus, worker_env


def _is_postsubmit_build(env) -> bool:
    """Return True when LUCI_CONTEXT indicates a postsubmit realm.

    Scoped strictly to ``:postsubmit`` so ``chromeos:staging`` (shared with
    staging CQ) and ``chromeos:firmware`` branch builders still run board tests.
    """
    luci_context_path = env.get("LUCI_CONTEXT")
    if not luci_context_path:
        return False
    try:
        with open(luci_context_path, encoding="utf-8") as f:
            ctx = json.load(f)
    except (OSError, ValueError) as e:
        logging.warning(
            "Failed to read LUCI_CONTEXT %s: %s", luci_context_path, e
        )
        return False
    if not isinstance(ctx, dict):
        return False
    realm = ctx.get("realm")
    if not isinstance(realm, dict):
        return False
    realm_name = realm.get("name", "")
    return isinstance(realm_name, str) and realm_name.endswith(":postsubmit")


def _get_cpu_count(opts):
    """Return clamped positive CPU budget from opts or host cpu_count."""
    raw_cpus = getattr(opts, "cpus", None)
    if raw_cpus is not None:
        return max(1, int(raw_cpus))
    return max(1, multiprocessing.cpu_count())


def build(_opts):
    """Builds one AP firmware targets.

    Reads FW_NAME from the adjacent firmware_target script,
    and builds that firmware.
    """
    write_metrics(
        getattr(_opts, "metrics", None), firmware_pb2.FwBuildMetricList()
    )
    if getattr(_opts, "code_coverage", False):
        return 0
    env = get_build_env(_opts)

    firmware_targets = get_sharded_targets(_opts, env)
    if not firmware_targets:
        return 0

    for build_target in firmware_targets:
        with file_lock():
            cmd = ["setup_board", "-b", build_target, "--force"]
            log_cmd(cmd, env=env)
            subprocess.run(cmd, env=env, check=True, stdin=subprocess.DEVNULL)

    max_workers, _, worker_env = _parallel_worker_config(
        _opts, len(firmware_targets), env
    )

    def _build_target(build_target):
        cmd = ["cros", "ap", "build", f"--build-target={build_target}"]
        log_cmd(cmd, env=worker_env)
        try:
            subprocess.run(
                cmd, env=worker_env, check=True, stdin=subprocess.DEVNULL
            )
            return True
        except subprocess.CalledProcessError as e:
            print(e)
            return False

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max_workers
    ) as executor:
        results = list(executor.map(_build_target, firmware_targets))

    failed_targets = [t for t, ok in zip(firmware_targets, results) if not ok]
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

# Relative `cros ap build` build cost per board (approximate wall minutes on
# load-aware firmware-ap-cq / firmware-ap-al-cq shards). Only used to balance
# shards; unlisted boards use DEFAULT_TARGET_BUILD_COST.
TARGET_BUILD_COST: Mapping[str, int] = types.MappingProxyType(
    {
        "nissa": 130,
        "brya": 97,
        "dedede": 73,
        "fatcat": 73,
        "brask": 69,
        "skywalker": 58,
        "rex": 56,
        "jacuzzi": 50,
        "ocelot": 49,
        "volteer": 48,
        "zork": 47,
        "grunt": 46,
        "brox": 42,
        "strongbad": 41,
        "hatch": 36,
        "corsola": 36,
        "skyrim": 35,
        "calypso": 28,
        "atria": 27,
        "bluey": 25,
        "puff": 24,
        "asurada": 23,
    }
)
DEFAULT_TARGET_BUILD_COST = 15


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


def _target_build_cost(target: str) -> int:
    """Return the relative build cost used to balance shards."""
    return TARGET_BUILD_COST.get(target, DEFAULT_TARGET_BUILD_COST)


def get_sharded_targets(opts, env=None):
    """Splits opts.firmware_targets on ',' and returns this shard's targets.

    Targets are assigned costliest first to the least-loaded shard so the
    slowest boards land on different shards. Equal-cost targets keep input
    order and break shard-load ties toward the lowest shard index, so
    uniform-cost lists still distribute round-robin. Targets within each
    shard preserve their original input order.
    """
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
        if shard_count == 1:
            return targets
        shards: list[list[tuple[int, str]]] = [[] for _ in range(shard_count)]
        loads = [0] * shard_count
        for index, target in sorted(
            enumerate(targets),
            key=lambda item: _target_build_cost(item[1]),
            reverse=True,
        ):
            lightest = loads.index(min(loads))
            shards[lightest].append((index, target))
            loads[lightest] += _target_build_cost(target)
        return [target for _, target in sorted(shards[shard_index - 1])]
    return targets


def parse_lcov_coverage(lcov_info_path):
    """Parses (covered_lines, total_lines) from an lcov info file."""
    total_lines = 0
    covered_lines = 0
    info_path = pathlib.Path(lcov_info_path)
    if not info_path.is_file():
        return 0, 0

    with open(info_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if line.startswith("LF:"):
                try:
                    total_lines += int(line[3:].strip())
                except ValueError:
                    pass
            elif line.startswith("LH:"):
                try:
                    covered_lines += int(line[3:].strip())
                except ValueError:
                    pass
    return covered_lines, total_lines


def normalize_lcov_info(info_path, base_dir, checkout_root):
    """Normalize SF: lines in an lcov info file to canonical checkout paths."""
    info_file = pathlib.Path(info_path)
    if not info_file.is_file():
        return
    base_path = pathlib.Path(base_dir)
    base_abs = pathlib.Path(os.path.abspath(base_path))
    base_real = base_path.resolve()
    vboot_abs = (
        pathlib.Path(
            os.path.abspath(
                pathlib.Path(checkout_root) / "src/platform/vboot_reference"
            )
        )
        if checkout_root
        else None
    )
    lines = []
    record = []
    drop_record = False
    with open(info_file, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if line.startswith("SF:"):
                src_path = line[3:].strip()
                p = pathlib.Path(src_path)
                resolved = (
                    (base_path / p).resolve()
                    if not p.is_absolute()
                    else p.resolve()
                )
                try:
                    rel = resolved.relative_to(base_real)
                    norm = base_abs / rel
                    if (
                        not norm.is_file()
                        and vboot_abs
                        and (vboot_abs / rel).is_file()
                    ):
                        norm = vboot_abs / rel
                except ValueError:
                    norm = resolved
                if str(norm).startswith(("/usr/include/", "/usr/lib/")):
                    drop_record = True
                record.append(f"SF:{norm}\n")
            elif line.strip() == "end_of_record":
                record.append(line)
                if not drop_record:
                    lines.extend(record)
                record = []
                drop_record = False
            else:
                record.append(line)
    if record and not drop_record:
        lines.extend(record)
    with open(info_file, "w", encoding="utf-8") as f:
        f.writelines(lines)


def pure_python_lcov_merge(info_files, output_info):
    """Fallback merge for LCOV files when lcov binary is unavailable."""
    records = collections.defaultdict(lambda: collections.defaultdict(int))
    for info_file in info_files:
        p = pathlib.Path(info_file)
        if not p.is_file():
            continue
        current_sf = None
        with open(p, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if line.startswith("SF:"):
                    current_sf = line[3:].strip()
                elif line.startswith("DA:") and current_sf:
                    parts = line[3:].split(",")
                    if len(parts) >= 2:
                        try:
                            records[current_sf][int(parts[0])] += int(parts[1])
                        except ValueError:
                            pass
                elif line == "end_of_record":
                    current_sf = None

    lines = []
    for sf, da_map in sorted(records.items()):
        lines.extend(["TN:\n", f"SF:{sf}\n"])
        lh = 0
        for lno, cnt in sorted(da_map.items()):
            if cnt > 0:
                lh += 1
            lines.append(f"DA:{lno},{cnt}\n")
        lines.extend([f"LF:{len(da_map)}\n", f"LH:{lh}\n", "end_of_record\n"])

    output_path = pathlib.Path(output_info)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.writelines(lines)
    return True


def _lcov_major_version(lcov_bin):
    """Returns the major version of the lcov binary, or 1 if unknown."""
    try:
        res = subprocess.run(
            [lcov_bin, "--version"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        match = re.search(r"(\d+)\.\d+", res.stdout or "")
        if match:
            return int(match.group(1))
    except OSError:
        pass
    return 1


def merge_lcov_files(info_files, output_info, cpus=4):
    """Merges multiple lcov .info files into output_info."""
    del cpus
    if not info_files:
        return False
    output_path = pathlib.Path(output_info)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if len(info_files) == 1:
        output_path.write_bytes(pathlib.Path(info_files[0]).read_bytes())
        return True

    lcov_bin = "lcov"
    lcov_major = _lcov_major_version(lcov_bin)
    branch_rc = (
        "branch_coverage=1" if lcov_major >= 2 else "lcov_branch_coverage=1"
    )
    cmd = [lcov_bin, "--rc", branch_rc]
    if lcov_major >= 2:
        cmd.extend(
            ["--ignore-errors", "inconsistent,mismatch,negative,unused,empty"]
        )
    cmd.extend(["-o", str(output_path)])
    for f in info_files:
        cmd.extend(["-a", str(f)])
    try:
        log_cmd(cmd)
        subprocess.run(
            cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return pure_python_lcov_merge(info_files, output_path)


def collect_ap_lcov(checkout_root, work_dir, cpus=4):
    """Run coverage builds and unit tests across AP firmware components."""
    work_path = pathlib.Path(work_dir)
    work_path.mkdir(parents=True, exist_ok=True)
    out_info = work_path / "lcov.info"

    coreboot_dir = checkout_root / "src/third_party/coreboot"
    libpayload_dir = coreboot_dir / "payloads/libpayload"
    depthcharge_dir = checkout_root / "src/platform/depthcharge"
    vboot_dir = checkout_root / "src/platform/vboot_reference"
    ec_include_dir = checkout_root / "src/platform/ec/include"
    info_files = []

    if (coreboot_dir / "Makefile").is_file() and (
        coreboot_dir / "tests/Makefile.mk"
    ).is_file():
        cb_build = work_path / "coreboot"
        cb_build.mkdir(parents=True, exist_ok=True)
        for target in ("unit-tests", "coverage-init", "coverage-report"):
            cmd = [
                "make",
                "-C",
                str(coreboot_dir),
                f"-j{cpus}",
                f"CPUS={cpus}",
                f"obj={cb_build}",
                f"objutil={cb_build / 'util'}",
                "COV=1",
                "COV_CORE_BASELINE=1",
            ]
            if vboot_dir.is_dir():
                cmd.append(f"VBOOT_SOURCE={vboot_dir}")
            cmd.append(target)
            log_cmd(cmd)
            subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
        cb_info = cb_build / "coverage" / "tests.info"
        if cb_info.is_file():
            normalize_lcov_info(cb_info, coreboot_dir, checkout_root)
            info_files.append(cb_info)

    if (libpayload_dir / "Makefile").is_file() and (
        libpayload_dir / "tests/Makefile.mk"
    ).is_file():
        lp_build = work_path / "libpayload"
        lp_build.mkdir(parents=True, exist_ok=True)
        for target in ("unit-tests", "coverage-init", "coverage-report"):
            cmd = [
                "make",
                "-C",
                str(libpayload_dir),
                f"-j{cpus}",
                f"CPUS={cpus}",
                f"obj={lp_build}",
                f"objutil={lp_build / 'util'}",
                "COV=1",
                "COV_BASELINE=1",
            ]
            if vboot_dir.is_dir():
                cmd.append(f"VBOOT_SOURCE={vboot_dir}")
            cmd.append(target)
            log_cmd(cmd)
            subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
        lp_info = lp_build / "coverage" / "tests.info"
        if lp_info.is_file():
            normalize_lcov_info(lp_info, libpayload_dir, checkout_root)
            info_files.append(lp_info)

    if (depthcharge_dir / "Makefile").is_file():
        dc_build = work_path / "depthcharge"
        dc_build.mkdir(parents=True, exist_ok=True)
        cmd = [
            "make",
            "-C",
            str(depthcharge_dir),
            f"-j{cpus}",
            f"obj={dc_build}",
            f"CB_SOURCE={coreboot_dir}",
            f"LP_SOURCE={libpayload_dir}",
            f"VB_SOURCE={vboot_dir}",
            "COV=1",
        ]
        if ec_include_dir.is_dir():
            cmd.append(f"EC_HEADERS={ec_include_dir}")
        cmd.append("coverage-report")
        log_cmd(cmd)
        subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
        dc_info = dc_build / "coverage" / "tests.info"
        if dc_info.is_file():
            normalize_lcov_info(dc_info, depthcharge_dir, checkout_root)
            info_files.append(dc_info)

    if (vboot_dir / "Makefile").is_file():
        vb_build = work_path / "vboot"
        vb_build.mkdir(parents=True, exist_ok=True)
        cmd = [
            "make",
            "-C",
            str(vboot_dir),
            f"-j{cpus}",
            f"BUILD={vb_build}",
            "COV=1",
            "coverage",
        ]
        log_cmd(cmd)
        subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
        vb_info = vb_build / "coverage.info"
        if vb_info.is_file():
            normalize_lcov_info(vb_info, vboot_dir, checkout_root)
            info_files.append(vb_info)

    if not info_files:
        print("No LCOV info files found during collection.")
        return None
    success = merge_lcov_files(info_files, out_info, cpus=cpus)
    return out_info if success and out_info.is_file() else None


def write_metrics(metrics_path, metric_list):
    """Writes a MetricList protobuf message as JSON."""
    if not metrics_path:
        return
    path = pathlib.Path(metrics_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json_format.MessageToJson(metric_list), encoding="utf-8")


def _build_lcov_metrics(info_path):
    """Build FwTestMetricList with ALL_MERGED coverage stats from info_path."""
    metrics = firmware_pb2.FwTestMetricList()
    if info_path and pathlib.Path(info_path).is_file():
        covered, total = parse_lcov_coverage(info_path)
        metric = metrics.value.add()
        metric.name = "ALL_MERGED"
        metric.covered_lines = covered
        metric.total_lines = total
        metric.coverage_percent = (
            round(100.0 * covered / total, 1) if total > 0 else 0.0
        )
    return metrics


def get_coverage_work_dir():
    """Returns the directory used for coverage artifacts."""
    try:
        return repository_prep.find_checkout() / "build" / "ap"
    except FileNotFoundError:
        return pathlib.Path(tempfile.gettempdir()) / (
            f"ap_coverage_{os.getuid()}"
        )


def _lcov_has_records(lcov_path):
    """Returns True if lcov_path contains at least one SF: source record."""
    try:
        with open(lcov_path, "r", encoding="utf-8", errors="replace") as f:
            return any(line.startswith("SF:") for line in f)
    except OSError:
        return False


def bundle_coverage(opts, bundle_dir, info):
    """Packages lcov.info (and optional HTML report) when requested."""
    code_coverage = getattr(opts, "code_coverage", False)
    want_html = getattr(opts, "html", False)
    if not code_coverage and not want_html:
        return
    lcov_file = next(
        (
            d / "lcov.info"
            for d in (get_coverage_work_dir(), bundle_dir)
            if (d / "lcov.info").is_file()
        ),
        None,
    )
    if code_coverage:
        tarball_path = (bundle_dir / "coverage.tbz2").resolve()
        with tempfile.TemporaryDirectory() as tmpdir:
            if lcov_file:
                work_cwd = lcov_file.parent.resolve()
            else:
                (pathlib.Path(tmpdir) / "lcov.info").write_text(
                    "", encoding="utf-8"
                )
                work_cwd = pathlib.Path(tmpdir)

            cmd = ["tar", "cfj", str(tarball_path), "lcov.info"]
            log_cmd(cmd, cwd=work_cwd)
            subprocess.run(
                cmd, check=True, cwd=work_cwd, stdin=subprocess.DEVNULL
            )

        meta = info.objects.add()
        meta.file_name = "coverage.tbz2"
        meta.lcov_info.type = (
            firmware_pb2.FirmwareArtifactInfo.LcovTarballInfo.LcovType.LCOV
        )

    shard_index, shard_count = get_shard_info(opts)
    is_sharded = bool(shard_count and shard_count > 1 and shard_index)
    if (
        want_html
        and not is_sharded
        and lcov_file
        and _lcov_has_records(lcov_file)
    ):
        html_dir = (bundle_dir / "html").resolve()
        html_dir.mkdir(parents=True, exist_ok=True)
        genhtml_bin = "genhtml"
        cmd = [
            genhtml_bin,
            "--branch-coverage",
            "-q",
            "-o",
            str(html_dir),
            "-t",
            "AP Firmware Coverage",
            "-s",
        ]
        if _lcov_major_version(genhtml_bin) >= 2:
            cmd.extend(
                [
                    "--synthesize-missing",
                    "--ignore-errors",
                    "inconsistent,inconsistent,mismatch,mismatch,"
                    "negative,negative,unused,unused,empty,empty,"
                    "source,source",
                ]
            )
        cmd.append(str(lcov_file.resolve()))
        try:
            cwd = repository_prep.find_checkout()
        except FileNotFoundError:
            cwd = lcov_file.parent.resolve()
        log_cmd(cmd, cwd=cwd)
        subprocess.run(cmd, check=True, cwd=cwd, stdin=subprocess.DEVNULL)
        meta = info.objects.add()
        meta.file_name = "html"
        meta.coverage_html.SetInParent()


def merge_shards(opts):
    """Merges coverage artifacts from multiple build shards into one report."""
    merge_dir = pathlib.Path(opts.merge_dir).resolve()
    if not merge_dir.is_dir():
        print(
            f"Error: Merge directory {opts.merge_dir} does not exist.",
            file=sys.stderr,
        )
        return 1

    output_tbz = merge_dir / "coverage.tbz2"
    out_dir = get_coverage_work_dir().resolve()
    merged_info = out_dir / "lcov.info"
    extracted_infos = []
    with (
        contextlib.redirect_stdout(sys.stderr),
        tempfile.TemporaryDirectory() as tmpdir,
    ):
        tmp_path = pathlib.Path(tmpdir)
        tbz_files = sorted(
            p
            for p in merge_dir.rglob("*.tbz2")
            if p.is_file() and p.resolve() != output_tbz
        )
        for idx, tbz_path in enumerate(tbz_files):
            shard_tmp = tmp_path / f"shard_{idx}_{tbz_path.stem}"
            shard_tmp.mkdir(parents=True, exist_ok=True)
            cmd = ["tar", "xjf", str(tbz_path.resolve())]
            log_cmd(cmd, cwd=shard_tmp)
            try:
                subprocess.run(
                    cmd,
                    cwd=shard_tmp,
                    check=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                )
                extracted_infos.extend(
                    p
                    for p in sorted(shard_tmp.rglob("*.info"))
                    if p.is_file() and p.stat().st_size > 0
                )
            except subprocess.CalledProcessError as e:
                print(f"Error: Failed to extract {tbz_path}: {e}")
                return 1

        for p in sorted(merge_dir.rglob("*.info")):
            if (
                p.is_file()
                and p.resolve() != merged_info
                and p.stat().st_size > 0
                and p not in extracted_infos
            ):
                extracted_infos.append(p)
        if not extracted_infos:
            print(f"Error: No .info files found to merge in {merge_dir}")
            return 1

        out_dir.mkdir(parents=True, exist_ok=True)
        if not merge_lcov_files(
            extracted_infos, merged_info, cpus=_get_cpu_count(opts)
        ):
            print("Error: Failed to merge LCOV files.")
            return 1

        cmd = ["tar", "cfj", str(output_tbz), "lcov.info"]
        log_cmd(cmd, cwd=out_dir)
        subprocess.run(
            cmd,
            cwd=out_dir,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )

        metrics = _build_lcov_metrics(merged_info)
        write_metrics(getattr(opts, "metrics", None), metrics)
    print(
        json.dumps({"metrics": json_format.MessageToDict(metrics)}), flush=True
    )
    return 0


def log_cmd(cmd, env=None, cwd=None):
    """Log subprocess command."""
    parts = []
    if cwd:
        parts.append(f"cd {shlex.quote(str(cwd))};")
    if env is not None:
        parts.append("env")
        parts.extend(
            f"{key}={shlex.quote(str(value))}" for key, value in env.items()
        )
    parts.append(" ".join(shlex.quote(str(x)) for x in cmd))
    print(" ".join(parts), flush=True)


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
    write_metrics(
        getattr(opts, "metrics", None), firmware_pb2.FwTestMetricList()
    )
    if getattr(opts, "code_coverage", False):
        if shard_index not in (None, 1):
            return 0
        merged_info = collect_ap_lcov(
            repository_prep.find_checkout(),
            get_coverage_work_dir(),
            cpus=_get_cpu_count(opts),
        )
        if merged_info is None:
            return 1
        write_metrics(
            getattr(opts, "metrics", None), _build_lcov_metrics(merged_info)
        )
        return 0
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
    board_test_targets = firmware_targets
    if _is_postsubmit_build(env):
        board_test_targets = firmware_targets[:1]
        logging.info(
            "Running board unit tests on representative target %s on "
            "postsubmit (skipping %d remaining targets).",
            board_test_targets[0],
            len(firmware_targets) - 1,
        )
    max_workers, jobs, worker_env = _parallel_worker_config(
        opts, len(board_test_targets), env
    )
    worker_env.setdefault("CROS_CLEAN_OUTDATED_PKGS", "0")

    def _test_target(build_target):
        try:
            cmd = [
                "cros",
                "build-packages",
                "-v",
                "--board",
                build_target,
                f"-j{jobs}",
                "--no-withrevdeps",
                "--no-eclean",
            ]
            if os.path.isdir(f"/build/{build_target}"):
                cmd.append("--skip-setup-board")
            cmd.extend(BOARD_BUILD_PACKAGES)
            with file_lock():
                log_cmd(cmd, env=worker_env)
                subprocess.run(
                    cmd,
                    env=worker_env,
                    check=True,
                    stdin=subprocess.DEVNULL,
                )
            test_cmd = [
                "cros_run_unit_tests",
                "--emerge-verbose",
                f"-j{jobs}",
                "--board",
                build_target,
                "--packages",
                " ".join(BOARD_TEST_PACKAGES),
                "--filter-only-cros-workon",
                "--no-testable-packages-ok",
            ]
            log_cmd(test_cmd, env=worker_env)
            subprocess.run(
                test_cmd,
                check=True,
                env=worker_env,
                stdin=subprocess.DEVNULL,
            )
            return True
        except subprocess.CalledProcessError as e:
            print(f"Tests failed for {build_target}: {e}")
            return False

    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max_workers
    ) as executor:
        results = list(executor.map(_test_target, board_test_targets))

    failed_targets = [t for t, ok in zip(board_test_targets, results) if not ok]
    if failed_targets:
        print(f"Some targets failed tests: {failed_targets}")
        return 1
    return ui_rointerop.run_ui_rointerop_tests(
        firmware_targets=firmware_targets,
        checkout_root=ROOT_DIR,
        cpus=_get_cpu_count(opts),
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
    bundle_coverage(opts, bundle_dir, info)
    firmware_targets = (
        []
        if getattr(opts, "code_coverage", False)
        else get_sharded_targets(opts)
    )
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
        type=int,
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
        required=False,
        default=None,
        help="File to write the json-encoded MetricsList proto message.",
    )
    parser.add_argument(
        "--code-coverage",
        dest="code_coverage",
        action="store_true",
        default=False,
        help="Build host-based unit tests for code coverage.",
    )

    parser.add_argument(
        "--html",
        action="store_true",
        default=False,
        help="Generate HTML coverage reports during bundle.",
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
    merge_cmd = sub_cmds.add_parser(
        "merge-shards",
        help="Merges coverage artifacts from multiple build shards",
    )
    merge_cmd.add_argument(
        "--merge-dir",
        required=True,
        help="Directory containing shard coverage.tbz2 files to merge.",
    )
    merge_cmd.set_defaults(func=merge_shards)

    return parser.parse_args(args)


def main(args):
    opts = parse_args(args)

    if not hasattr(opts, "func"):
        print("Must select a valid sub command!")
        return -1

    if getattr(opts.func, "__name__", "") in ("bundle", "merge_shards"):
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
