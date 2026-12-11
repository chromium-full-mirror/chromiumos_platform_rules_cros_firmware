#!/usr/bin/env python3
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for ap.ui_rointerop."""

from collections.abc import Mapping, Sequence
import dataclasses
import io
import pathlib
import struct
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

import ui_rointerop


_TEST_CBAR_HEADER_STRUCT = struct.Struct("<4sIII")
_TEST_CBAR_DENTRY_STRUCT = struct.Struct("<32sII")


def _build_cbar_archive(entries: Sequence[tuple[str, bytes]]) -> bytes:
    """Serializes a Depthcharge CBAR binary archive for unit tests.

    Args:
        entries: Sequence of ``(member_name, payload)`` pairs to pack.

    Returns:
        Valid little-endian CBAR archive bytes.
    """
    entry_count = len(entries)
    first_data_offset = (
        _TEST_CBAR_HEADER_STRUCT.size
        + entry_count * _TEST_CBAR_DENTRY_STRUCT.size
    )
    dentries = bytearray()
    payload_bytes = bytearray()
    current_offset = first_data_offset
    for member_name, payload in entries:
        dentries.extend(
            _TEST_CBAR_DENTRY_STRUCT.pack(
                member_name.encode("ascii"), current_offset, len(payload)
            )
        )
        payload_bytes.extend(payload)
        current_offset += len(payload)
    total_size = first_data_offset + len(payload_bytes)
    header = _TEST_CBAR_HEADER_STRUCT.pack(b"CBAR", 0, total_size, entry_count)
    return bytes(header + dentries + payload_bytes)


@dataclasses.dataclass(frozen=True)
class _LapisWorkspace:
    """Synthetic workspace paths for a single-model lapis validation test.

    Attributes:
        build_root: Temporary sysroot parent containing ``fatcat/firmware``.
        ro_tarball_path: Temporary shipped RO tarball for ``lapis``.
    """

    build_root: pathlib.Path
    ro_tarball_path: pathlib.Path


def _create_tarball(
    tarball_path: pathlib.Path, contents_by_name: Mapping[str, bytes]
) -> None:
    """Creates a ``.tar.bz2`` archive with the given member byte payloads.

    Args:
        tarball_path: Output archive path.
        contents_by_name: Raw byte contents keyed by tar member name.
    """
    with tarfile.open(tarball_path, "w:bz2") as archive:
        for member_name, payload in contents_by_name.items():
            member_info = tarfile.TarInfo(name=member_name)
            member_info.size = len(payload)
            archive.addfile(member_info, io.BytesIO(payload))


def _fake_build_validators(
    checkout_root: pathlib.Path,
    variants: Sequence[ui_rointerop.ValidatorVariant],
    work_directory: pathlib.Path,
    cpus: int,
) -> Mapping[ui_rointerop.ValidatorVariant, pathlib.Path]:
    """Returns synthetic validator binary paths for unit tests.

    Args:
        checkout_root: Unused checkout root path.
        variants: Requested Kconfig variants.
        work_directory: Scratch build directory.
        cpus: Unused parallelism count.

    Returns:
        Mapping of variant to synthetic executable path.
    """
    del checkout_root, cpus
    return {
        variant: work_directory
        / f"validator_{variant.detachable}_{variant.physical_presence_keyboard}"
        for variant in variants
    }


def _populate_lapis_workspace(
    root: pathlib.Path, ro_uri: str
) -> _LapisWorkspace:
    """Creates a minimal checkout, sysroot image, and shipped RO tarball.

    Args:
        root: Temporary root directory.
        ro_uri: Shipped RO GCS URI to register in ``lapis.txtpb``.

    Returns:
        Structured paths for the synthetic workspace.
    """
    (root / "src/platform/depthcharge/screenshot").mkdir(parents=True)
    (root / "src/platform/depthcharge/screenshot/validate.c").touch()

    txtpb_path = root / "src/platform/firmware-config/lapis/lapis.txtpb"
    txtpb_path.parent.mkdir(parents=True)
    txtpb_path.write_text(
        'model: "lapis"\n'
        "ap_firmware {\n"
        "  ro_firmware {\n"
        f'    uri: "{ro_uri}"\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    build_root = root / "build"
    firmware_directory = build_root / "fatcat" / "firmware"
    firmware_directory.mkdir(parents=True)
    (firmware_directory / "image-lapis.bin").write_bytes(b"candidate")

    ro_tarball_path = root / "lapis.16650.89.0.tar.bz2"
    _create_tarball(ro_tarball_path, {"image-lapis.bin": b"shipped-ro"})
    return _LapisWorkspace(
        build_root=build_root, ro_tarball_path=ro_tarball_path
    )


class UiRointeropTest(unittest.TestCase):
    """Unit tests for Depthcharge UI RO-interop runner."""

    def test_given_tarball_members_when_selected_then_prefers_exact_model_bin(
        self,
    ) -> None:
        members = [
            tarfile.TarInfo(name="image-lapis.serial.bin"),
            tarfile.TarInfo(name="image-lapis.dev.bin"),
            tarfile.TarInfo(name="image-lapis.bin"),
            tarfile.TarInfo(name="ec.bin"),
        ]
        for member in members:
            member.type = tarfile.REGTYPE

        selected = ui_rointerop.select_ap_image_member(members, "lapis")

        self.assertIsNotNone(selected)
        self.assertEqual(selected.name, "image-lapis.bin")

    def test_given_ec_and_ap_bins_when_model_differs_then_prefers_ap_image(
        self,
    ) -> None:
        members = [
            tarfile.TarInfo(name="ec.bin"),
            tarfile.TarInfo(name="image-brya0.bin"),
        ]
        for member in members:
            member.type = tarfile.REGTYPE

        selected = ui_rointerop.select_ap_image_member(members, "brya")

        self.assertIsNotNone(selected)
        self.assertEqual(selected.name, "image-brya0.bin")

    def test_given_only_serial_bin_when_selected_then_falls_back_to_serial(
        self,
    ) -> None:
        member = tarfile.TarInfo(name="image-kinmen.serial.bin")
        member.type = tarfile.REGTYPE

        selected = ui_rointerop.select_ap_image_member([member], "kinmen")

        self.assertEqual(selected, member)

    def test_given_missing_validator_source_when_run_then_skips_cleanly(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            exit_code = ui_rointerop.run_ui_rointerop_tests(
                firmware_targets=("fatcat",),
                checkout_root=pathlib.Path(temporary_directory),
                warn_only=False,
            )

        self.assertEqual(exit_code, 0)

    @mock.patch.object(ui_rointerop.subprocess, "run", autospec=True)
    @mock.patch.object(
        ui_rointerop,
        "_extract_ui_cbfs",
        autospec=True,
        return_value=("locales", "vbgfx.bin"),
    )
    @mock.patch.object(
        ui_rointerop, "_download_unique_ro_tarballs", autospec=True
    )
    @mock.patch.object(
        ui_rointerop,
        "_build_validators",
        autospec=True,
        side_effect=_fake_build_validators,
    )
    @mock.patch.object(
        ui_rointerop.shutil,
        "which",
        autospec=True,
        return_value="/usr/bin/cbfstool",
    )
    def test_given_mismatched_ro_when_warn_only_then_logs_warning_and_passes(
        self,
        _mock_which: mock.MagicMock,
        _mock_build: mock.MagicMock,
        mock_download: mock.MagicMock,
        _mock_extract: mock.MagicMock,
        mock_subprocess_run: mock.MagicMock,
    ) -> None:
        ro_uri = "gs://firmware-image-archive/lapis.16650.89.0.tar.bz2"
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            workspace = _populate_lapis_workspace(root, ro_uri)
            mock_download.return_value = {ro_uri: workspace.ro_tarball_path}
            mock_subprocess_run.side_effect = [
                subprocess.CompletedProcess(
                    args=("validate",), returncode=0, stdout="PASS\n", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=("validate",), returncode=0, stdout="PASS\n", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=("validate",),
                    returncode=1,
                    stdout="FAIL: missing navigate_header.bmp\n",
                    stderr=(
                        "FAIL [en/DEV]: File 'navigate_header.bmp' not found\n"
                    ),
                ),
            ]

            with self.assertLogs(level="INFO") as captured_logs:
                warn_exit = ui_rointerop.run_ui_rointerop_tests(
                    firmware_targets=("fatcat",),
                    checkout_root=root,
                    cpus=1,
                    warn_only=True,
                    build_root=workspace.build_root,
                )

        self.assertEqual(warn_exit, 0)
        combined_logs = "\n".join(captured_logs.output)
        self.assertIn(
            "FAIL [fatcat/lapis shipped-ro:lapis.16650.89.0.tar.bz2]",
            combined_logs,
        )
        self.assertIn("File 'navigate_header.bmp' not found", combined_logs)
        self.assertIn("2 passed, 1 failed, 0 skipped", combined_logs)

    @mock.patch.object(
        ui_rointerop.subprocess,
        "run",
        autospec=True,
        side_effect=subprocess.TimeoutExpired(cmd=("validate",), timeout=120),
    )
    @mock.patch.object(
        ui_rointerop,
        "_extract_ui_cbfs",
        autospec=True,
        return_value=("locales", "vbgfx.bin"),
    )
    @mock.patch.object(
        ui_rointerop, "_download_unique_ro_tarballs", autospec=True
    )
    @mock.patch.object(
        ui_rointerop,
        "_build_validators",
        autospec=True,
        side_effect=_fake_build_validators,
    )
    @mock.patch.object(
        ui_rointerop.shutil,
        "which",
        autospec=True,
        return_value="/usr/bin/cbfstool",
    )
    def test_given_validator_timeout_when_strict_then_returns_nonzero(
        self,
        _mock_which: mock.MagicMock,
        _mock_build: mock.MagicMock,
        mock_download: mock.MagicMock,
        _mock_extract: mock.MagicMock,
        _mock_subprocess_run: mock.MagicMock,
    ) -> None:
        ro_uri = "gs://firmware-image-archive/lapis.16650.89.0.tar.bz2"
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            workspace = _populate_lapis_workspace(root, ro_uri)
            mock_download.return_value = {ro_uri: workspace.ro_tarball_path}
            with self.assertLogs(level="WARNING") as captured_logs:
                exit_code = ui_rointerop.run_ui_rointerop_tests(
                    firmware_targets=("fatcat",),
                    checkout_root=root,
                    cpus=1,
                    warn_only=False,
                    build_root=workspace.build_root,
                )

        self.assertEqual(exit_code, 1)
        self.assertIn("timed out", "\n".join(captured_logs.output))

    @mock.patch.object(ui_rointerop.subprocess, "run", autospec=True)
    @mock.patch.object(
        ui_rointerop,
        "_extract_ui_cbfs",
        autospec=True,
        side_effect=RuntimeError("boom"),
    )
    @mock.patch.object(
        ui_rointerop,
        "_download_unique_ro_tarballs",
        autospec=True,
        return_value={},
    )
    @mock.patch.object(
        ui_rointerop,
        "_build_validators",
        autospec=True,
        side_effect=_fake_build_validators,
    )
    @mock.patch.object(
        ui_rointerop.shutil,
        "which",
        autospec=True,
        return_value="/usr/bin/cbfstool",
    )
    def test_given_worker_crash_when_warn_only_then_returns_zero(
        self,
        _mock_which: mock.MagicMock,
        _mock_build: mock.MagicMock,
        _mock_download: mock.MagicMock,
        _mock_extract: mock.MagicMock,
        _mock_subprocess_run: mock.MagicMock,
    ) -> None:
        ro_uri = "gs://firmware-image-archive/lapis.16650.89.0.tar.bz2"
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            workspace = _populate_lapis_workspace(root, ro_uri)
            with self.assertLogs(level="WARNING") as captured_logs:
                exit_code = ui_rointerop.run_ui_rointerop_tests(
                    firmware_targets=("fatcat",),
                    checkout_root=root,
                    cpus=1,
                    warn_only=True,
                    build_root=workspace.build_root,
                )

        self.assertEqual(exit_code, 0)
        self.assertIn(
            "Unexpected validation error: boom", "\n".join(captured_logs.output)
        )

    def test_given_valid_cbar_when_unpacked_then_writes_member_files(
        self,
    ) -> None:
        exact_max_name = "a" * 28 + ".bmp"
        archive_bytes = _build_cbar_archive(
            (("title.bmp", b"BM1234"), (exact_max_name, b"BM5678"))
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            archive_path = root / "locale_en.bin"
            archive_path.write_bytes(archive_bytes)
            destination_directory = root / "locale" / "ro" / "en"

            unpacked_names = ui_rointerop.unpack_cbar_archive(
                archive_path, destination_directory
            )

            self.assertEqual(unpacked_names, ("title.bmp", exact_max_name))
            self.assertEqual(
                (destination_directory / "title.bmp").read_bytes(), b"BM1234"
            )
            self.assertEqual(
                (destination_directory / exact_max_name).read_bytes(), b"BM5678"
            )

    def test_given_invalid_cbar_when_unpacked_then_raises_without_writing(
        self,
    ) -> None:
        duplicate_bytes = _build_cbar_archive(
            (("title.bmp", b"BM1"), ("title.bmp", b"BM2"))
        )
        unsafe_bytes = _build_cbar_archive((("../escape.bmp", b"BM00"),))
        reserved_bytes = _build_cbar_archive((("locales", b"en,0\n"),))
        bad_offset_header = _TEST_CBAR_HEADER_STRUCT.pack(b"CBAR", 0, 56, 1)
        bad_offset_bytes = bad_offset_header + _TEST_CBAR_DENTRY_STRUCT.pack(
            b"title.bmp", 100, 4
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            cases = (
                ("bad_magic.bin", b"BAD!" + b"\x00" * 16, "invalid CBAR"),
                ("duplicate.bin", duplicate_bytes, "duplicate entry name"),
                ("unsafe.bin", unsafe_bytes, "unsafe entry name"),
                ("reserved.bin", reserved_bytes, "unsafe entry name"),
                ("bounds.bin", bad_offset_bytes, "invalid offset/size"),
            )
            for filename, payload, expected_pattern in cases:
                with self.subTest(filename=filename):
                    archive_path = root / filename
                    archive_path.write_bytes(payload)
                    output_directory = root / f"output_{filename}"
                    with self.assertRaisesRegex(ValueError, expected_pattern):
                        ui_rointerop.unpack_cbar_archive(
                            archive_path,
                            output_directory,
                            disallowed_names=frozenset({"locales"}),
                        )
                    self.assertFalse(output_directory.exists())


if __name__ == "__main__":
    unittest.main()
