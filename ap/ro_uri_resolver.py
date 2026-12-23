# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Discovers built AP images, Depthcharge UI configs, and shipped RO URIs."""

from collections.abc import Mapping, Sequence, Set
import dataclasses
import json
import logging
import pathlib
import re


_IMAGE_FILENAME_RE = re.compile(r"^image-(?P<model>[^.]+)\.bin$")
_KCONFIG_NOT_SET_RE = re.compile(r"^#\s*(?P<symbol>CONFIG_\w+)\s+is not set$")
_TXTPB_MODEL_RE = re.compile(r'^model:\s*"(?P<model>[^"]+)"', re.MULTILINE)
_TXTPB_AP_FIRMWARE_RE = re.compile(r"\bap_firmware\s*\{")
_TXTPB_RO_FIRMWARE_RE = re.compile(r"\bro_firmware\s*\{")
_TXTPB_URI_RE = re.compile(r'\buri:\s*"(?P<uri>[^"]+)"')

_KCONFIG_ENABLED_SUFFIX = "=y"
_KCONFIG_DISABLED_SUFFIX = "=n"
_BCS_SCHEME = "bcs://"
_GS_SCHEME = "gs://"
_BCS_GS_BUCKET = "gs://chromeos-binaries/HOME"
_FIRMWARE_CONFIG_GLOB = "src/platform/firmware-config/*/*.txtpb"
_PROJECT_CONFIG_GLOB = (
    "src/project/*/*/sw_build_config/platform/chromeos-config/"
    "generated/project-config.json"
)


@dataclasses.dataclass(frozen=True)
class DepthchargeUiConfig:
    """UI-relevant Kconfig flags parsed from a Depthcharge config file.

    Attributes:
        headless: True when the board has no firmware UI display.
        detachable: True when the board uses tablet volume/power navigation.
        physical_presence_keyboard: True when physical presence uses keyboard.
    """

    headless: bool = False
    detachable: bool = False
    physical_presence_keyboard: bool = True


@dataclasses.dataclass(frozen=True)
class BuiltApImage:
    """Metadata for one built AP firmware image in a board sysroot.

    Attributes:
        target: Board/target name (for example, ``"fatcat"``).
        model: Firmware image model name (for example, ``"lapis"``).
        image_path: Path to ``image-<model>.bin``.
        ui_config: Parsed Depthcharge UI configuration for the image.
    """

    target: str
    model: str
    image_path: pathlib.Path
    ui_config: DepthchargeUiConfig


def parse_depthcharge_ui_config(
    config_path: pathlib.Path,
) -> DepthchargeUiConfig:
    """Parses UI-affecting Kconfig flags from a Depthcharge ``.config`` file.

    Args:
        config_path: Path to ``image-<model>.depthcharge.config``.

    Returns:
        Parsed UI flags, or default clamshell flags if the file is absent.
    """
    if not config_path.is_file():
        return DepthchargeUiConfig()

    enabled_flags: set[str] = set()
    disabled_flags: set[str] = set()
    for raw_line in config_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if line.endswith(_KCONFIG_ENABLED_SUFFIX):
            enabled_flags.add(line.removesuffix(_KCONFIG_ENABLED_SUFFIX))
        elif line.endswith(_KCONFIG_DISABLED_SUFFIX):
            disabled_flags.add(line.removesuffix(_KCONFIG_DISABLED_SUFFIX))
        else:
            not_set_match = _KCONFIG_NOT_SET_RE.fullmatch(line)
            if not_set_match:
                disabled_flags.add(not_set_match.group("symbol"))

    headless = (
        "CONFIG_HEADLESS" in enabled_flags
        or "CONFIG_SKIP_UI_DISPLAY" in enabled_flags
    )
    detachable = "CONFIG_DETACHABLE" in enabled_flags
    # src/vboot/Kconfig defaults CONFIG_PHYSICAL_PRESENCE_KEYBOARD to y unless
    # explicitly disabled (for example, Chromeboxes with a recovery button).
    if "CONFIG_PHYSICAL_PRESENCE_KEYBOARD" in enabled_flags:
        physical_presence_keyboard = True
    elif "CONFIG_PHYSICAL_PRESENCE_KEYBOARD" in disabled_flags:
        physical_presence_keyboard = False
    else:
        physical_presence_keyboard = True

    return DepthchargeUiConfig(
        headless=headless,
        detachable=detachable,
        physical_presence_keyboard=physical_presence_keyboard,
    )


def discover_built_ap_images(
    firmware_targets: Sequence[str],
    build_root: pathlib.Path = pathlib.Path("/build"),
) -> tuple[BuiltApImage, ...]:
    """Discovers built AP images and Depthcharge configs for firmware targets.

    Args:
        firmware_targets: Board/target names (for example, ``("fatcat",)``).
        build_root: Sysroot parent directory containing ``<target>/firmware``.

    Returns:
        Sorted tuple of discovered built AP images.
    """
    images: list[BuiltApImage] = []
    for target in sorted(set(firmware_targets)):
        firmware_directory = build_root / target / "firmware"
        if not firmware_directory.is_dir():
            continue
        for image_path in sorted(firmware_directory.glob("image-*.bin")):
            filename_match = _IMAGE_FILENAME_RE.fullmatch(image_path.name)
            if not filename_match:
                continue
            model = filename_match.group("model")
            config_path = (
                firmware_directory / f"image-{model}.depthcharge.config"
            )
            images.append(
                BuiltApImage(
                    target=target,
                    model=model,
                    image_path=image_path,
                    ui_config=parse_depthcharge_ui_config(config_path),
                )
            )
    return tuple(images)


def resolve_bcs_uri(bcs_overlay: str, raw_uri: str) -> str | None:
    """Converts a ``bcs://`` or ``gs://`` firmware URI to a ``gs://`` URI.

    Args:
        bcs_overlay: ChromeOS overlay name (for example,
            ``"overlay-brya-private"``).
        raw_uri: Raw ``main-ro-image`` value from ``project-config.json``.

    Returns:
        Resolved ``gs://`` URI, or ``None`` if the input cannot be resolved.
    """
    if raw_uri.startswith(_GS_SCHEME):
        return raw_uri if len(raw_uri) > len(_GS_SCHEME) else None
    if not raw_uri.startswith(_BCS_SCHEME) or not bcs_overlay:
        return None
    bcs_name = bcs_overlay.removeprefix("overlay-")
    ebuild_name = bcs_name.removesuffix("-private")
    filename = raw_uri.removeprefix(_BCS_SCHEME)
    if not ebuild_name or not filename:
        return None
    return (
        f"{_BCS_GS_BUCKET}/bcs-{bcs_name}/{bcs_overlay}/"
        f"chromeos-base/chromeos-firmware-{ebuild_name}/{filename}"
    )


def _extract_ap_ro_uri_from_txtpb(content: str) -> str | None:
    """Extracts ``ap_firmware.ro_firmware.uri`` using brace-depth tracking.

    Args:
        content: Raw textproto content from a ``firmware-config`` file.

    Returns:
        Extracted ``gs://`` URI string, or ``None`` if absent.
    """
    in_ap_firmware = False
    ap_depth = 0
    in_ro_firmware = False
    ro_depth = 0

    for raw_line in content.splitlines():
        line = raw_line.split("#", maxsplit=1)[0].strip()
        if not line:
            continue
        if not in_ap_firmware:
            ap_match = _TXTPB_AP_FIRMWARE_RE.search(line)
            if not ap_match:
                continue
            in_ap_firmware = True
            line = line[ap_match.end() :]
            ap_depth = 1
        open_count = line.count("{")
        close_count = line.count("}")

        if not in_ro_firmware:
            ro_match = _TXTPB_RO_FIRMWARE_RE.search(line)
            if ro_match:
                in_ro_firmware = True
                ro_tail = line[ro_match.end() :]
                ro_depth = 1 + ro_tail.count("{") - ro_tail.count("}")
                uri_match = _TXTPB_URI_RE.search(ro_tail)
                if uri_match:
                    return uri_match.group("uri")
                if ro_depth <= 0:
                    in_ro_firmware = False
        else:
            uri_match = _TXTPB_URI_RE.search(line)
            if uri_match:
                return uri_match.group("uri")
            ro_depth += open_count - close_count
            if ro_depth <= 0:
                in_ro_firmware = False

        ap_depth += open_count - close_count
        if ap_depth <= 0:
            return None
    return None


def _collect_firmware_config_uris(
    checkout_root: pathlib.Path,
) -> Mapping[str, Set[str]]:
    """Reads shipped AP RO URIs from ``src/platform/firmware-config`` files.

    Args:
        checkout_root: Root directory of the ChromeOS checkout.

    Returns:
        Mapping of model/image name to set of ``gs://`` RO tarball URIs.
    """
    uris_by_model: dict[str, set[str]] = {}
    for config_path in sorted(checkout_root.glob(_FIRMWARE_CONFIG_GLOB)):
        try:
            content = config_path.read_text(encoding="utf-8")
        except OSError as error:
            logging.warning("Failed to read %s: %s", config_path, error)
            continue
        ro_uri = _extract_ap_ro_uri_from_txtpb(content)
        if not ro_uri:
            continue
        model_match = _TXTPB_MODEL_RE.search(content)
        if model_match:
            uris_by_model.setdefault(model_match.group("model"), set()).add(
                ro_uri
            )
        tarball_stem = (
            ro_uri.rsplit("/", maxsplit=1)[-1].split(".", maxsplit=1)[0].lower()
        )
        if tarball_stem:
            uris_by_model.setdefault(tarball_stem, set()).add(ro_uri)
    return uris_by_model


def _collect_project_config_uris(
    checkout_root: pathlib.Path,
) -> Mapping[str, Set[str]]:
    """Reads shipped AP RO URIs from ``project-config.json`` files.

    Args:
        checkout_root: Root directory of the ChromeOS checkout.

    Returns:
        Mapping of AP image name to set of ``gs://`` RO tarball URIs.
    """
    uris_by_model: dict[str, set[str]] = {}
    for config_path in sorted(checkout_root.glob(_PROJECT_CONFIG_GLOB)):
        try:
            payload = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            logging.warning("Failed to parse %s: %s", config_path, error)
            continue
        chromeos_section = payload.get("chromeos") or {}
        configs = chromeos_section.get("configs") or []
        for device_config in configs:
            firmware = device_config.get("firmware") or {}
            raw_uri = firmware.get("main-ro-image")
            if not raw_uri:
                continue
            resolved_uri = resolve_bcs_uri(
                firmware.get("bcs-overlay") or "", raw_uri
            )
            if not resolved_uri:
                continue
            build_targets = firmware.get("build-targets") or {}
            keys = {
                key
                for key in (
                    build_targets.get("coreboot")
                    or firmware.get("image-name")
                    or device_config.get("name"),
                    firmware.get("image-name"),
                )
                if key
            }
            for key in keys:
                uris_by_model.setdefault(key, set()).add(resolved_uri)
    return uris_by_model


def load_shipped_ro_uris_by_model(
    checkout_root: pathlib.Path,
) -> Mapping[str, tuple[str, ...]]:
    """Loads the deduplicated union of shipped AP RO URIs for every model.

    Args:
        checkout_root: Root directory of the ChromeOS checkout.

    Returns:
        Mapping of model name to sorted tuple of shipped RO ``gs://`` URIs.
    """
    combined_uris_by_model: dict[str, set[str]] = {}
    for source_uris_by_model in (
        _collect_firmware_config_uris(checkout_root),
        _collect_project_config_uris(checkout_root),
    ):
        for model, uris in source_uris_by_model.items():
            combined_uris_by_model.setdefault(model, set()).update(uris)
    return {
        model: tuple(sorted(uris))
        for model, uris in combined_uris_by_model.items()
    }
