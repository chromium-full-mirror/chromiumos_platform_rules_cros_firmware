#!/usr/bin/env python3
# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Unit tests for ap.ro_uri_resolver."""

import json
import pathlib
import tempfile
import unittest

import ro_uri_resolver


def _write_project_config(
    checkout_root: pathlib.Path,
    relative_path: pathlib.Path,
    device_configs: list[dict[str, object]],
) -> None:
    """Writes a synthetic ``project-config.json`` under ``checkout_root``.

    Args:
        checkout_root: Root directory of the temporary checkout.
        relative_path: Relative path to the ``project-config.json`` file.
        device_configs: List of config entries under ``chromeos.configs``.
    """
    config_path = checkout_root / relative_path
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"chromeos": {"configs": device_configs}}),
        encoding="utf-8",
    )


class RoUriResolverTest(unittest.TestCase):
    """Tests for AP image discovery, Kconfig parsing, and RO URI resolution."""

    def test_given_missing_config_when_parsed_then_returns_clamshell_defaults(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config = ro_uri_resolver.parse_depthcharge_ui_config(
                pathlib.Path(temporary_directory) / "missing.config"
            )

        self.assertEqual(
            config,
            ro_uri_resolver.DepthchargeUiConfig(
                headless=False,
                detachable=False,
                physical_presence_keyboard=True,
            ),
        )

    def test_given_chromebox_config_when_parsed_then_disables_pp_keyboard(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = pathlib.Path(temporary_directory) / "dc.config"
            config_path.write_text(
                "# CONFIG_PHYSICAL_PRESENCE_KEYBOARD is not set\n",
                encoding="utf-8",
            )

            config = ro_uri_resolver.parse_depthcharge_ui_config(config_path)

        self.assertEqual(
            config,
            ro_uri_resolver.DepthchargeUiConfig(
                headless=False,
                detachable=False,
                physical_presence_keyboard=False,
            ),
        )

    def test_given_detachable_config_when_parsed_then_sets_detachable_flags(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = pathlib.Path(temporary_directory) / "dc.config"
            config_path.write_text(
                "CONFIG_DETACHABLE=y\nCONFIG_PHYSICAL_PRESENCE_KEYBOARD=n\n",
                encoding="utf-8",
            )

            config = ro_uri_resolver.parse_depthcharge_ui_config(config_path)

        self.assertEqual(
            config,
            ro_uri_resolver.DepthchargeUiConfig(
                headless=False,
                detachable=True,
                physical_presence_keyboard=False,
            ),
        )

    def test_given_headless_config_when_parsed_then_marks_headless(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            config_path = pathlib.Path(temporary_directory) / "dc.config"
            config_path.write_text("CONFIG_HEADLESS=y\n", encoding="utf-8")

            config = ro_uri_resolver.parse_depthcharge_ui_config(config_path)

        self.assertTrue(config.headless)

    def test_given_sysroot_when_discovered_then_skips_serial_images(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            build_root = pathlib.Path(temporary_directory)
            firmware_directory = build_root / "fatcat" / "firmware"
            firmware_directory.mkdir(parents=True)
            lapis_image = firmware_directory / "image-lapis.bin"
            lapis_image.write_bytes(b"ap")
            (firmware_directory / "image-lapis.serial.bin").write_bytes(
                b"serial"
            )
            (firmware_directory / "image-lapis.depthcharge.config").write_text(
                "CONFIG_PHYSICAL_PRESENCE_KEYBOARD=y\n", encoding="utf-8"
            )

            images = ro_uri_resolver.discover_built_ap_images(
                ("fatcat", "fatcat", "missing"), build_root=build_root
            )

        self.assertEqual(
            images,
            (
                ro_uri_resolver.BuiltApImage(
                    target="fatcat",
                    model="lapis",
                    image_path=lapis_image,
                    ui_config=ro_uri_resolver.DepthchargeUiConfig(
                        headless=False,
                        detachable=False,
                        physical_presence_keyboard=True,
                    ),
                ),
            ),
        )

    def test_given_bcs_and_gs_uris_when_resolved_then_returns_gs_path(
        self,
    ) -> None:
        self.assertEqual(
            ro_uri_resolver.resolve_bcs_uri(
                "overlay-fizz-labstation-private",
                "bcs://Fizz.14505.253.0.tbz2",
            ),
            "gs://chromeos-binaries/HOME/bcs-fizz-labstation-private/"
            "overlay-fizz-labstation-private/chromeos-base/"
            "chromeos-firmware-fizz-labstation/Fizz.14505.253.0.tbz2",
        )
        self.assertEqual(
            ro_uri_resolver.resolve_bcs_uri("", "gs://bucket/lapis.tar.bz2"),
            "gs://bucket/lapis.tar.bz2",
        )
        self.assertIsNone(ro_uri_resolver.resolve_bcs_uri("", "gs://"))
        self.assertIsNone(
            ro_uri_resolver.resolve_bcs_uri("", "bcs://Taniks.tbz2")
        )

    def test_given_config_sources_when_loaded_then_indexes_coreboot_and_stem(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            checkout_root = pathlib.Path(temporary_directory)
            txtpb_path = (
                checkout_root
                / "src/platform/firmware-config/coolum/coolum_prime.txtpb"
            )
            txtpb_path.parent.mkdir(parents=True)
            txtpb_path.write_text(
                'model: "coolum_prime"\n'
                "ap_firmware {\n"
                '  # ro_firmware { uri: "gs://ignored/comment.tar.bz2" }\n'
                "  ro_firmware {\n"
                '    uri: "gs://firmware-image-archive/'
                'coolum.16904.0.0.tar.bz2"\n'
                "  }\n"
                "}\n"
                "ec_firmware {\n"
                "  ro_firmware {\n"
                '    uri: "gs://firmware-image-archive/coolum.EC.tar.bz2"\n'
                "  }\n"
                "}\n",
                encoding="utf-8",
            )
            _write_project_config(
                checkout_root,
                pathlib.Path(
                    "src/project/brya/brya0/sw_build_config/platform/"
                    "chromeos-config/generated/project-config.json"
                ),
                [
                    {
                        "name": "brya0",
                        "firmware": {
                            "bcs-overlay": "overlay-brya-private",
                            "build-targets": {"coreboot": "brya0"},
                            "main-ro-image": "bcs://Brya0.14505.1.0.tbz2",
                        },
                    }
                ],
            )

            ro_uris_by_model = ro_uri_resolver.load_shipped_ro_uris_by_model(
                checkout_root
            )

        self.assertEqual(
            ro_uris_by_model["coolum"],
            ("gs://firmware-image-archive/coolum.16904.0.0.tar.bz2",),
        )
        self.assertEqual(
            ro_uris_by_model["coolum_prime"],
            ("gs://firmware-image-archive/coolum.16904.0.0.tar.bz2",),
        )
        self.assertEqual(
            ro_uris_by_model["brya0"],
            (
                "gs://chromeos-binaries/HOME/bcs-brya-private/"
                "overlay-brya-private/chromeos-base/"
                "chromeos-firmware-brya/Brya0.14505.1.0.tbz2",
            ),
        )


if __name__ == "__main__":
    unittest.main()
