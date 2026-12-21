# Copyright 2026 The ChromiumOS Authors
# Use of this source code is governed by a BSD-style license that can be
# found in the LICENSE file.

"""Runs Depthcharge host RO/RW UI asset validation for built AP images."""

from collections.abc import Mapping, Sequence, Set
from concurrent import futures
import dataclasses
import hashlib
import json
import logging
import lzma
import pathlib
import shutil
import struct
import subprocess
import tarfile
import tempfile
import zlib

# pylint: disable=import-error
import ro_uri_resolver


_RO_STATIC_CBFS_FILES = frozenset({"locales", "vbgfx.bin", "font.bin"})
_RO_LOCALE_PREFIX = "locale_"
_RW_LOCALE_PREFIX = "rw_locale_"
_CBFS_ARCHIVE_SUFFIX = ".bin"
_RO_CBFS_REGION = "COREBOOT"
_RW_CBFS_REGION = "FW_MAIN_A"

# Top-level loose bmpblk directory entries that vbgfx.bin must not overwrite
# because vbgfx.bin unpacks directly into the root bmpblk directory.
_VBGFX_RESERVED_NAMES = frozenset({"locales", "glyph", "locale"})

# Depthcharge CBAR binary layout from libpayload/include/archive.h:
# 16-byte directory header (4-byte magic "CBAR", uint32 version=0, uint32 total
# size, uint32 entry count) followed by count * 40-byte dentries (32-byte name,
# uint32 offset, uint32 size).
_CBAR_MAGIC = b"CBAR"
_CBAR_VERSION = 0
_CBAR_HEADER_STRUCT = struct.Struct("<4sIII")
_CBAR_DENTRY_STRUCT = struct.Struct("<32sII")
_EXCLUDED_IMAGE_SUFFIXES = (
    ".serial.bin",
    ".dev.bin",
    ".net.bin",
    ".netboot.bin",
)

# Cap logged validator error lines per failing check so CQ logs stay readable
# while still surfacing the primary missing bitmaps and layout overflows.
_MAX_STDERR_LINES_TO_LOG = 10

# Per-invocation wall-clock bound for rendering all screens across all locales;
# typical runs complete in 2-10s even for 50-locale builds.
_VALIDATOR_TIMEOUT_SECONDS = 120

# Short SHA-256 hex prefix avoids filename collisions between same-named
# tarballs from different GCS buckets while keeping paths concise.
_URI_HASH_PREFIX_LENGTH = 12

# Bound gsutil retries and download concurrency so transient GCS failures do
# not stall CQ for tens of minutes across multi-board builds.
_GS_COPY_RETRIES = 2
_MAX_DOWNLOAD_WORKERS = 8

# Default JSON report path relative to the ChromeOS checkout root so
# out-of-chroot recipe steps (UploadTestResults) can read and upload results.
_RESULTS_RELATIVE_PATH = (
    pathlib.Path("src")
    / "platform"
    / "rules_cros_firmware"
    / "ap"
    / "ui_rointerop_results.json"
)
_SHIPPED_RO_CHECK_PREFIX = "shipped-ro:"


@dataclasses.dataclass(frozen=True, order=True)
class ValidatorVariant:
    """Compiled Depthcharge UI validator Kconfig variant.

    Attributes:
        detachable: True when compiled with ``CONFIG_DETACHABLE=1``.
        physical_presence_keyboard: True when compiled with
            ``CONFIG_PHYSICAL_PRESENCE_KEYBOARD=1``.
    """

    detachable: bool
    physical_presence_keyboard: bool


@dataclasses.dataclass(frozen=True)
class UiCheckResult:
    """Outcome of a single Depthcharge host UI validation run.

    Attributes:
        target: Board/target name (for example, ``"fatcat"``).
        model: Firmware image model name.
        check_name: Human-readable label identifying RO/RW inputs and mode.
        passed: True when the validator exited with zero errors.
        skipped: True when the check could not run (for example, fetch error).
        summary: One-line validator summary or skip reason.
        error_lines: Leading validator stderr lines when ``passed`` is False.
    """

    target: str
    model: str
    check_name: str
    passed: bool
    skipped: bool = False
    summary: str = ""
    error_lines: tuple[str, ...] = ()


def _uri_basename(uri: str) -> str:
    """Returns the trailing filename component of a ``gs://`` URI.

    Args:
        uri: Full GCS URI string.

    Returns:
        Filename portion after the final ``/``.
    """
    return uri.rsplit("/", maxsplit=1)[-1]


def select_ap_image_member(
    members: Sequence[tarfile.TarInfo], model: str
) -> tarfile.TarInfo | None:
    """Selects the primary AP firmware ``.bin`` member from a tarball.

    Args:
        members: Archive members from an AP firmware tarball.
        model: Firmware image model name (for example, ``"lapis"``).

    Returns:
        Best matching regular-file member, or ``None`` if no ``.bin`` exists.
    """
    binary_members = [
        member
        for member in members
        if member.isfile() and pathlib.Path(member.name).name.endswith(".bin")
    ]
    if not binary_members:
        return None

    exact_name = f"image-{model}.bin"
    for member in binary_members:
        if pathlib.Path(member.name).name == exact_name:
            return member

    ap_prefixed_binaries = [
        member
        for member in binary_members
        if pathlib.Path(member.name).name.startswith("image-")
    ]
    base_pool = ap_prefixed_binaries or binary_members
    regular_binaries = [
        member
        for member in base_pool
        if not pathlib.Path(member.name).name.endswith(_EXCLUDED_IMAGE_SUFFIXES)
    ]
    candidates = regular_binaries or base_pool
    model_prefix = f"image-{model}"
    model_matches = [
        member
        for member in candidates
        if pathlib.Path(member.name).name.startswith(model_prefix)
    ]
    pool = model_matches or candidates
    return min(
        pool,
        key=lambda member: (
            len(pathlib.Path(member.name).name),
            pathlib.Path(member.name).name,
        ),
    )


def _unpack_ap_image_from_tarball(
    tarball_path: pathlib.Path, model: str, destination_path: pathlib.Path
) -> pathlib.Path | None:
    """Extracts the primary AP ``.bin`` image from a firmware tarball safely.

    Args:
        tarball_path: Path to the downloaded ``.tar.bz2`` or ``.tbz2`` tarball.
        model: Firmware image model name.
        destination_path: Output file path for the extracted AP binary.

    Returns:
        ``destination_path`` on success, or ``None`` on archive/lookup error.
    """
    try:
        with tarfile.open(tarball_path, "r:*") as archive:
            member = select_ap_image_member(archive.getmembers(), model)
            if member is None:
                return None
            extracted_stream = archive.extractfile(member)
            if extracted_stream is None:
                return None
            with extracted_stream, destination_path.open("wb") as output_file:
                shutil.copyfileobj(extracted_stream, output_file)
    except (
        tarfile.TarError,
        OSError,
        EOFError,
        lzma.LZMAError,
        zlib.error,
    ) as error:
        logging.warning("Failed to unpack %s: %s", tarball_path.name, error)
        return None
    return destination_path


def _is_safe_archive_member_name(name: str) -> bool:
    """Checks whether an archive entry or locale name is a single safe segment.

    Args:
        name: Filename or locale code to validate.

    Returns:
        True when ``name`` is non-empty and contains no path traversal tokens.
    """
    if not name or name in {".", ".."}:
        return False
    return (
        "/" not in name and "\\" not in name and pathlib.Path(name).name == name
    )


def _is_safe_cbfs_filename(name: str, rw_only: bool) -> bool:
    """Checks whether a CBFS entry name is a safe UI asset filename.

    Args:
        name: CBFS entry name from ``cbfstool print``.
        rw_only: True to match only ``rw_locale_*.bin`` overrides.

    Returns:
        True when ``name`` has no path separators and matches a UI asset.
    """
    if not _is_safe_archive_member_name(name):
        return False
    if not rw_only and name in _RO_STATIC_CBFS_FILES:
        return True
    prefix = _RW_LOCALE_PREFIX if rw_only else _RO_LOCALE_PREFIX
    if not (name.startswith(prefix) and name.endswith(_CBFS_ARCHIVE_SUFFIX)):
        return False
    locale_code = name.removeprefix(prefix).removesuffix(_CBFS_ARCHIVE_SUFFIX)
    return _is_safe_archive_member_name(locale_code)


@dataclasses.dataclass(frozen=True)
class _CbarHeader:
    """Validated CBAR binary archive header metadata.

    Attributes:
        total_size: Total archive size in bytes declared in the header.
        entry_count: Number of directory entries in the archive.
        first_data_offset: Byte offset where member payloads begin.
    """

    total_size: int
    entry_count: int
    first_data_offset: int


@dataclasses.dataclass(frozen=True)
class _CbarEntry:
    """Validated CBAR member directory entry.

    Attributes:
        name: Safe member filename decoded from the 32-byte dentry slot.
        offset: Payload byte offset from the start of the archive.
        size: Payload length in bytes.
    """

    name: str
    offset: int
    size: int


def _parse_cbar_header(archive_bytes: bytes, archive_name: str) -> _CbarHeader:
    """Validates and parses a Depthcharge CBAR binary archive header.

    Args:
        archive_bytes: Complete raw bytes of the CBAR archive.
        archive_name: Filename used in validation error messages.

    Returns:
        Validated ``_CbarHeader`` metadata.

    Raises:
        ValueError: If header size, magic, version, or entry count is invalid.
    """
    if len(archive_bytes) < _CBAR_HEADER_STRUCT.size:
        raise ValueError(f"{archive_name}: truncated CBAR header")
    magic, version, total_size, entry_count = _CBAR_HEADER_STRUCT.unpack_from(
        archive_bytes, 0
    )
    if magic != _CBAR_MAGIC or version != _CBAR_VERSION:
        raise ValueError(
            f"{archive_name}: invalid CBAR header "
            f"(magic={magic!r}, version={version})"
        )
    if total_size != len(archive_bytes):
        raise ValueError(
            f"{archive_name}: header size {total_size} != file size "
            f"{len(archive_bytes)}"
        )
    first_data_offset = (
        _CBAR_HEADER_STRUCT.size + entry_count * _CBAR_DENTRY_STRUCT.size
    )
    if first_data_offset > total_size:
        raise ValueError(
            f"{archive_name}: invalid CBAR entry count {entry_count}"
        )
    return _CbarHeader(
        total_size=total_size,
        entry_count=entry_count,
        first_data_offset=first_data_offset,
    )


def _parse_cbar_entries(
    archive_bytes: bytes,
    archive_name: str,
    header: _CbarHeader,
    disallowed_names: Set[str],
) -> tuple[_CbarEntry, ...]:
    """Validates and parses all directory entries in a CBAR archive.

    Args:
        archive_bytes: Complete raw bytes of the CBAR archive.
        archive_name: Filename used in validation error messages.
        header: Validated archive header metadata.
        disallowed_names: Entry names rejected to avoid colliding with sibling
            directories or metadata files.

    Returns:
        Tuple of validated ``_CbarEntry`` records.

    Raises:
        ValueError: If entry names, uniqueness, or payload bounds fail checks.
    """
    entries: list[_CbarEntry] = []
    seen_names: set[str] = set()
    for index in range(header.entry_count):
        dentry_offset = (
            _CBAR_HEADER_STRUCT.size + index * _CBAR_DENTRY_STRUCT.size
        )
        raw_name, entry_offset, entry_size = _CBAR_DENTRY_STRUCT.unpack_from(
            archive_bytes, dentry_offset
        )
        try:
            member_name = raw_name.split(b"\x00", maxsplit=1)[0].decode("ascii")
        except UnicodeDecodeError as error:
            raise ValueError(
                f"{archive_name}: non-ASCII entry name at index {index}"
            ) from error
        if (
            not _is_safe_archive_member_name(member_name)
            or member_name in disallowed_names
        ):
            raise ValueError(
                f"{archive_name}: unsafe entry name {member_name!r}"
            )
        if member_name in seen_names:
            raise ValueError(
                f"{archive_name}: duplicate entry name {member_name!r}"
            )
        if (
            entry_offset < header.first_data_offset
            or entry_offset > header.total_size
            or entry_offset + entry_size > header.total_size
        ):
            raise ValueError(
                f"{archive_name}: invalid offset/size for {member_name!r}"
            )
        seen_names.add(member_name)
        entries.append(
            _CbarEntry(name=member_name, offset=entry_offset, size=entry_size)
        )
    return tuple(entries)


def unpack_cbar_archive(
    archive_path: pathlib.Path,
    destination_directory: pathlib.Path,
    disallowed_names: Set[str] = frozenset(),
) -> tuple[str, ...]:
    """Unpacks a Depthcharge CBAR archive into loose bitmap files.

    Args:
        archive_path: Path to the extracted CBAR ``.bin`` archive.
        destination_directory: Output directory for unpacked bitmap files.
        disallowed_names: Entry names rejected before writing any output files.

    Returns:
        Tuple of unpacked entry filenames.

    Raises:
        ValueError: If the CBAR header, bounds, or entry filenames are invalid.
    """
    archive_bytes = archive_path.read_bytes()
    header = _parse_cbar_header(archive_bytes, archive_path.name)
    entries = _parse_cbar_entries(
        archive_bytes, archive_path.name, header, disallowed_names
    )
    destination_directory.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        (destination_directory / entry.name).write_bytes(
            archive_bytes[entry.offset : entry.offset + entry.size]
        )
    return tuple(entry.name for entry in entries)


def archive_destination_directory(
    output_directory: pathlib.Path, cbfs_name: str
) -> pathlib.Path:
    """Maps a UI CBFS CBAR archive name to its loose bmpblk subdirectory.

    Args:
        output_directory: Root loose bmpblk directory.
        cbfs_name: Validated UI CBAR filename from CBFS.

    Returns:
        Subdirectory under ``output_directory`` where entries belong.

    Raises:
        ValueError: If ``cbfs_name`` is not a recognized CBAR archive name.
    """
    if cbfs_name == "vbgfx.bin":
        return output_directory
    if cbfs_name == "font.bin":
        return output_directory / "glyph"
    for prefix, section in (
        (_RO_LOCALE_PREFIX, "ro"),
        (_RW_LOCALE_PREFIX, "rw"),
    ):
        if cbfs_name.startswith(prefix) and cbfs_name.endswith(
            _CBFS_ARCHIVE_SUFFIX
        ):
            locale_code = cbfs_name.removeprefix(prefix).removesuffix(
                _CBFS_ARCHIVE_SUFFIX
            )
            if _is_safe_archive_member_name(locale_code):
                return output_directory / "locale" / section / locale_code
    raise ValueError(f"Unexpected CBAR filename: {cbfs_name}")


def _extract_single_cbfs_asset(
    cbfstool_path: pathlib.Path,
    image_path: pathlib.Path,
    region: str,
    name: str,
    output_directory: pathlib.Path,
    staging_directory: pathlib.Path,
) -> None:
    """Extracts one UI CBFS entry and unpacks CBAR archives into bmpblk layout.

    Args:
        cbfstool_path: Path to the ``cbfstool`` executable.
        image_path: Path to the AP firmware ``.bin`` image.
        region: FMAP region name (``COREBOOT`` or ``FW_MAIN_A``).
        name: Validated CBFS entry filename.
        output_directory: Root loose bmpblk directory.
        staging_directory: Shared temporary directory for extracted CBAR files.

    Raises:
        subprocess.CalledProcessError: If ``cbfstool extract`` fails.
        ValueError: If an extracted CBAR archive is malformed.
    """
    is_cbar_archive = name != "locales"
    if is_cbar_archive:
        extract_target = staging_directory / name
    else:
        extract_target = output_directory / name
    try:
        subprocess.run(
            [
                str(cbfstool_path),
                str(image_path),
                "extract",
                "-r",
                region,
                "-n",
                name,
                "-f",
                str(extract_target),
            ],
            capture_output=True,
            check=True,
            text=True,
        )
        if is_cbar_archive:
            if name == "vbgfx.bin":
                disallowed_names: Set[str] = _VBGFX_RESERVED_NAMES
            else:
                disallowed_names = frozenset()
            unpack_cbar_archive(
                extract_target,
                archive_destination_directory(output_directory, name),
                disallowed_names=disallowed_names,
            )
    finally:
        if is_cbar_archive:
            extract_target.unlink(missing_ok=True)


def _extract_ui_cbfs(
    cbfstool_path: pathlib.Path,
    image_path: pathlib.Path,
    region: str,
    output_directory: pathlib.Path,
    rw_only: bool,
) -> tuple[str, ...]:
    """Extracts and unpacks Depthcharge UI CBFS assets into loose bmpblk layout.

    Args:
        cbfstool_path: Path to the ``cbfstool`` executable.
        image_path: Path to the AP firmware ``.bin`` image.
        region: FMAP region name (``COREBOOT`` or ``FW_MAIN_A``).
        output_directory: Root directory for the unpacked loose bmpblk tree.
        rw_only: True to extract only ``rw_locale_*.bin`` overrides.

    Returns:
        Tuple of extracted CBFS filenames.

    Raises:
        subprocess.CalledProcessError: If ``cbfstool`` fails.
        ValueError: If any extracted CBAR archive is malformed.
    """
    output_directory.mkdir(parents=True, exist_ok=True)
    listing = subprocess.run(
        [str(cbfstool_path), str(image_path), "print", "-r", region, "-k"],
        capture_output=True,
        check=True,
        text=True,
    )
    extracted_names: list[str] = []
    with tempfile.TemporaryDirectory(
        prefix="cbfs_extract_"
    ) as staging_directory_name:
        staging_directory = pathlib.Path(staging_directory_name)
        for raw_line in listing.stdout.splitlines():
            name = raw_line.split("\t", maxsplit=1)[0].strip()
            if not _is_safe_cbfs_filename(name, rw_only=rw_only):
                continue
            _extract_single_cbfs_asset(
                cbfstool_path,
                image_path,
                region,
                name,
                output_directory,
                staging_directory,
            )
            extracted_names.append(name)
    return tuple(extracted_names)


def _build_validators(
    checkout_root: pathlib.Path,
    variants: Sequence[ValidatorVariant],
    work_directory: pathlib.Path,
    cpus: int,
) -> Mapping[ValidatorVariant, pathlib.Path]:
    """Builds Depthcharge's host validator once per unique UI Kconfig pair.

    Args:
        checkout_root: Root directory of the ChromeOS checkout.
        variants: Unique ``ValidatorVariant`` instances needed for this run.
        work_directory: Temporary build root for validator object directories.
        cpus: Parallel Make jobs to use.

    Returns:
        Mapping of ``ValidatorVariant`` to compiled executable path.

    Raises:
        subprocess.CalledProcessError: If building ``validate-screenshot``
            fails.
    """
    depthcharge_directory = checkout_root / "src" / "platform" / "depthcharge"
    ec_headers_override: list[str] = []
    ec_include = checkout_root / "src" / "platform" / "ec" / "include"
    ec_legacy_include = (
        checkout_root / "src" / "platform" / "ec-legacy" / "include"
    )
    if (
        not (ec_include / "ec_commands.h").is_file()
        and (ec_legacy_include / "ec_commands.h").is_file()
    ):
        ec_headers_override = [f"EC_HEADERS={ec_legacy_include}"]

    validator_by_variant: dict[ValidatorVariant, pathlib.Path] = {}
    for variant in sorted(set(variants)):
        build_directory = (
            work_directory / f"validator_d{int(variant.detachable)}"
            f"_k{int(variant.physical_presence_keyboard)}"
        )
        command = [
            "make",
            f"-j{max(1, cpus)}",
            f"obj={build_directory}",
            f"VALIDATE_DETACHABLE={int(variant.detachable)}",
            f"VALIDATE_PP_KEYBOARD={int(variant.physical_presence_keyboard)}",
            *ec_headers_override,
            "validate-screenshot",
        ]
        logging.info("Building Depthcharge UI validator: %s", " ".join(command))
        subprocess.run(command, cwd=depthcharge_directory, check=True)
        validator_by_variant[variant] = (
            build_directory / "screenshot" / "validate" / "run"
        )
    return validator_by_variant


def _download_single_tarball(
    uri: str, cache_directory: pathlib.Path
) -> pathlib.Path | None:
    """Downloads one shipped RO tarball from GCS into ``cache_directory``.

    Args:
        uri: Shipped RO ``gs://`` URI to download.
        cache_directory: Directory storing cached downloaded tarballs.

    Returns:
        Downloaded local tarball path, or ``None`` if download failed.
    """
    # Import chromite lazily so unit tests can run standalone outside cros_sdk.
    # pylint: disable=import-outside-toplevel
    from chromite.lib import gs

    digest = hashlib.sha256(uri.encode("utf-8")).hexdigest()[
        :_URI_HASH_PREFIX_LENGTH
    ]
    destination = cache_directory / f"{digest}_{_uri_basename(uri)}"
    try:
        gs.GSContext(retries=_GS_COPY_RETRIES).Copy(uri, str(destination))
        return destination
    except (gs.GSContextException, OSError) as error:
        logging.warning(
            "Skipping shipped RO URI %s (download failed): %s", uri, error
        )
        return None


def _download_unique_ro_tarballs(
    uris: Sequence[str], cache_directory: pathlib.Path
) -> Mapping[str, pathlib.Path | None]:
    """Downloads each unique shipped RO tarball URI in parallel.

    Args:
        uris: Shipped RO ``gs://`` URIs to download.
        cache_directory: Directory storing cached downloaded tarballs.

    Returns:
        Mapping of URI to downloaded local path, or ``None`` if download failed.
    """
    unique_uris = sorted(set(uris))
    if not unique_uris:
        return {}
    cache_directory.mkdir(parents=True, exist_ok=True)
    max_workers = min(_MAX_DOWNLOAD_WORKERS, len(unique_uris))
    tarball_path_by_uri: dict[str, pathlib.Path | None] = {}
    with futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_by_uri = {
            uri: executor.submit(_download_single_tarball, uri, cache_directory)
            for uri in unique_uris
        }
        for uri, future in future_by_uri.items():
            try:
                tarball_path_by_uri[uri] = future.result()
            except Exception as error:  # pylint: disable=broad-exception-caught
                logging.warning(
                    "Skipping shipped RO URI %s (unexpected error): %s",
                    uri,
                    error,
                )
                tarball_path_by_uri[uri] = None
    return tarball_path_by_uri


def _format_subprocess_error(
    prefix: str, error: subprocess.CalledProcessError
) -> str:
    """Formats a ``CalledProcessError`` including its trimmed stderr detail.

    Args:
        prefix: Short description of the failing step.
        error: Caught subprocess exception.

    Returns:
        Single-line error summary string.
    """
    stderr_detail = (error.stderr or "").strip().splitlines()
    if stderr_detail:
        return f"{prefix}: {stderr_detail[-1]}"
    return f"{prefix}: exit={error.returncode}"


def _run_validator(
    validator_path: pathlib.Path,
    target: str,
    model: str,
    check_name: str,
    ro_directory: pathlib.Path,
    rw_directory: pathlib.Path | None,
    locale: str,
    skip_ro_screens: bool = False,
) -> UiCheckResult:
    """Executes the compiled Depthcharge UI validator on one RO/RW asset pair.

    Args:
        validator_path: Path to the compiled ``validate/run`` executable.
        target: Board/target name.
        model: Firmware image model name.
        check_name: Human-readable label for this validation check.
        ro_directory: Directory of unpacked RO bmpblk UI assets.
        rw_directory: Optional directory of unpacked RW ``locale/rw/`` assets.
        locale: Locale code or ``"all"``.
        skip_ro_screens: True to validate only RW screens (old-RO + new-RW).

    Returns:
        Structured validation outcome.
    """
    command = [
        str(validator_path),
        "--ro-dir",
        str(ro_directory),
        "--locale",
        locale,
    ]
    if rw_directory is not None:
        command.extend(["--rw-dir", str(rw_directory)])
    if skip_ro_screens:
        command.append("--skip-ro-screens")

    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            check=False,
            text=True,
            timeout=_VALIDATOR_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return UiCheckResult(
            target=target,
            model=model,
            check_name=check_name,
            passed=False,
            summary=f"validator timed out after {_VALIDATOR_TIMEOUT_SECONDS}s",
        )

    stderr_lines = tuple(
        line.strip() for line in completed.stderr.splitlines() if line.strip()
    )
    if completed.stdout.strip():
        summary = completed.stdout.strip()
    elif stderr_lines:
        summary = stderr_lines[0]
    else:
        summary = f"exit={completed.returncode}"
    return UiCheckResult(
        target=target,
        model=model,
        check_name=check_name,
        passed=completed.returncode == 0,
        summary=summary,
        error_lines=stderr_lines[:_MAX_STDERR_LINES_TO_LOG],
    )


def _extract_cbfs_or_error(
    image: ro_uri_resolver.BuiltApImage,
    cbfstool_path: pathlib.Path,
    image_path: pathlib.Path,
    region: str,
    output_directory: pathlib.Path,
    check_name: str,
    label: str,
    skip_on_extract_error: bool,
) -> UiCheckResult | None:
    """Extracts and unpacks CBFS UI assets, returning a failure result on error.

    Args:
        image: Candidate AP image metadata for target and model labels.
        cbfstool_path: Path to ``cbfstool``.
        image_path: Firmware ``.bin`` image to extract from.
        region: FMAP region name (``COREBOOT`` or ``FW_MAIN_A``).
        output_directory: Destination loose bmpblk root directory.
        check_name: Check label recorded on error.
        label: Human-readable description of the image section being unpacked.
        skip_on_extract_error: True to mark ``cbfstool`` failures as skipped.

    Returns:
        ``None`` on success, or a failing/skipped ``UiCheckResult`` on error.
    """
    try:
        _extract_ui_cbfs(
            cbfstool_path,
            image_path,
            region,
            output_directory,
            rw_only=(region == _RW_CBFS_REGION),
        )
    except subprocess.CalledProcessError as error:
        return UiCheckResult(
            target=image.target,
            model=image.model,
            check_name=check_name,
            passed=False,
            skipped=skip_on_extract_error,
            summary=_format_subprocess_error(
                f"Failed to extract {label} CBFS", error
            ),
        )
    except ValueError as error:
        return UiCheckResult(
            target=image.target,
            model=image.model,
            check_name=check_name,
            passed=False,
            summary=f"Invalid {label} CBAR archive: {error}",
        )
    return None


def _validate_shipped_ro(
    image: ro_uri_resolver.BuiltApImage,
    ro_uri: str,
    tarball_path: pathlib.Path | None,
    candidate_rw_directory: pathlib.Path,
    validator_path: pathlib.Path,
    cbfstool_path: pathlib.Path,
    shipped_directory: pathlib.Path,
    locale: str,
) -> UiCheckResult:
    """Validates one shipped RO tarball paired with candidate RW overrides.

    Args:
        image: Candidate AP image metadata.
        ro_uri: Source GCS URI of the shipped RO tarball.
        tarball_path: Local path to the downloaded RO tarball, or ``None``.
        candidate_rw_directory: Extracted candidate ``FW_MAIN_A`` UI directory.
        validator_path: Compiled Depthcharge UI validator binary.
        cbfstool_path: Path to ``cbfstool``.
        shipped_directory: Scratch directory for this shipped RO image.
        locale: Locale code or ``"all"``.

    Returns:
        Validation outcome for the shipped-RO + candidate-RW pair.
    """
    check_name = f"shipped-ro:{_uri_basename(ro_uri)}"
    if tarball_path is None:
        return UiCheckResult(
            target=image.target,
            model=image.model,
            check_name=check_name,
            passed=False,
            skipped=True,
            summary=f"RO tarball unavailable: {ro_uri}",
        )

    shipped_directory.mkdir(parents=True, exist_ok=True)
    ro_image_path = _unpack_ap_image_from_tarball(
        tarball_path, image.model, shipped_directory / "ro.bin"
    )
    if ro_image_path is None:
        return UiCheckResult(
            target=image.target,
            model=image.model,
            check_name=check_name,
            passed=False,
            skipped=True,
            summary=f"No AP .bin found inside {tarball_path.name}",
        )

    shipped_assets_directory = shipped_directory / "bmpblk"
    try:
        extract_error = _extract_cbfs_or_error(
            image,
            cbfstool_path,
            ro_image_path,
            _RO_CBFS_REGION,
            shipped_assets_directory,
            check_name,
            "shipped RO",
            skip_on_extract_error=True,
        )
    finally:
        ro_image_path.unlink(missing_ok=True)
    if extract_error is not None:
        return extract_error

    return _run_validator(
        validator_path,
        image.target,
        image.model,
        check_name,
        shipped_assets_directory,
        candidate_rw_directory,
        locale=locale,
        skip_ro_screens=True,
    )


def _validate_single_model(
    image: ro_uri_resolver.BuiltApImage,
    validator_path: pathlib.Path,
    cbfstool_path: pathlib.Path,
    shipped_ro_uris: Sequence[str],
    tarball_path_by_uri: Mapping[str, pathlib.Path | None],
    model_work_directory: pathlib.Path,
    locale: str,
) -> tuple[UiCheckResult, ...]:
    """Runs self-RO/RW and shipped-RO/RW UI checks for one built AP image.

    Args:
        image: Discovered candidate AP image and its UI Kconfig flags.
        validator_path: Compiled Depthcharge UI validator for ``image``.
        cbfstool_path: Path to ``cbfstool``.
        shipped_ro_uris: Shipped RO tarball URIs associated with ``image``.
        tarball_path_by_uri: Downloaded local tarball paths keyed by URI.
        model_work_directory: Scratch directory isolated to this model.
        locale: Locale code or ``"all"``.

    Returns:
        Tuple of all validation outcomes produced for this model.
    """
    candidate_ro_directory = model_work_directory / "candidate_ro"
    candidate_rw_directory = model_work_directory / "candidate_rw"
    ro_extract_error = _extract_cbfs_or_error(
        image,
        cbfstool_path,
        image.image_path,
        _RO_CBFS_REGION,
        candidate_ro_directory,
        "extract-candidate-ro",
        "candidate RO",
        skip_on_extract_error=False,
    )
    if ro_extract_error is not None:
        return (ro_extract_error,)

    rw_extract_error = _extract_cbfs_or_error(
        image,
        cbfstool_path,
        image.image_path,
        _RW_CBFS_REGION,
        candidate_rw_directory,
        "extract-candidate-rw",
        "candidate RW",
        skip_on_extract_error=True,
    )
    if rw_extract_error is not None:
        if not rw_extract_error.skipped:
            return (rw_extract_error,)
        self_ro_result = _run_validator(
            validator_path,
            image.target,
            image.model,
            "self",
            candidate_ro_directory,
            None,
            locale=locale,
        )
        return (self_ro_result, rw_extract_error)

    results: list[UiCheckResult] = [
        _run_validator(
            validator_path,
            image.target,
            image.model,
            "self",
            candidate_ro_directory,
            candidate_rw_directory,
            locale=locale,
        )
    ]
    for index, ro_uri in enumerate(shipped_ro_uris):
        results.append(
            _validate_shipped_ro(
                image=image,
                ro_uri=ro_uri,
                tarball_path=tarball_path_by_uri.get(ro_uri),
                candidate_rw_directory=candidate_rw_directory,
                validator_path=validator_path,
                cbfstool_path=cbfstool_path,
                shipped_directory=model_work_directory / f"shipped_{index}",
                locale=locale,
            )
        )
    return tuple(results)


def _result_status(result: UiCheckResult) -> str:
    """Returns the ResultDB-compatible status string for ``result``.

    Args:
        result: Completed validation outcome for one model check.

    Returns:
        ``"SKIP"``, ``"PASS"``, or ``"FAIL"``.
    """
    if result.skipped:
        return "SKIP"
    if result.passed:
        return "PASS"
    return "FAIL"


def _serialize_result(result: UiCheckResult) -> dict[str, object]:
    """Serializes one validation outcome for JSON reporting.

    Args:
        result: Completed validation outcome for one model check.

    Returns:
        JSON-serializable dictionary representing ``result``.
    """
    return {
        "target": result.target,
        "model": result.model,
        "check_name": result.check_name,
        "status": _result_status(result),
        "summary": result.summary,
        "error_lines": list(result.error_lines),
    }


def _write_results_report(
    results: Sequence[UiCheckResult],
    warn_only: bool,
    output_path: pathlib.Path,
) -> None:
    """Atomically writes a structured JSON summary of UI validation outcomes.

    Args:
        results: All per-model validation outcomes.
        warn_only: True when failures are reported as non-blocking warnings.
        output_path: Destination JSON file path inside the checkout.
    """
    serialized_results = [_serialize_result(result) for result in results]
    failed_entries = [
        entry for entry in serialized_results if entry["status"] == "FAIL"
    ]
    shipped_ro_failed_count = sum(
        1
        for entry in failed_entries
        if str(entry["check_name"]).startswith(_SHIPPED_RO_CHECK_PREFIX)
    )
    payload: dict[str, object] = {
        "warn_only": warn_only,
        "counts": {
            "passed": sum(
                1 for entry in serialized_results if entry["status"] == "PASS"
            ),
            "failed": len(failed_entries),
            "skipped": sum(
                1 for entry in serialized_results if entry["status"] == "SKIP"
            ),
            "self_failed": len(failed_entries) - shipped_ro_failed_count,
            "shipped_ro_failed": shipped_ro_failed_count,
        },
        "results": serialized_results,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = output_path.with_suffix(".json.tmp")
    temporary_path.write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )
    temporary_path.replace(output_path)


def _log_results(results: Sequence[UiCheckResult], warn_only: bool) -> int:
    """Logs validation outcomes and returns the process exit status.

    Args:
        results: All per-model validation outcomes.
        warn_only: True to log failures as warnings and return ``0``.

    Returns:
        ``0`` on success or when ``warn_only`` is True; ``1`` otherwise.
    """
    passed_count = 0
    failed_count = 0
    skipped_count = 0
    for result in results:
        label = f"{result.target}/{result.model} {result.check_name}"
        if result.skipped:
            skipped_count += 1
            logging.warning("SKIP [%s]: %s", label, result.summary)
        elif result.passed:
            passed_count += 1
            logging.info("PASS [%s]: %s", label, result.summary)
        else:
            failed_count += 1
            logging.warning("FAIL [%s]: %s", label, result.summary)
            for error_line in result.error_lines:
                logging.warning("  %s", error_line)

    logging.info(
        "UI RO-interop summary: %d passed, %d failed, %d skipped "
        "(warn_only=%s)",
        passed_count,
        failed_count,
        skipped_count,
        warn_only,
    )
    if failed_count > 0 and not warn_only:
        return 1
    return 0


def _run_model_pool(
    active_images: Sequence[ro_uri_resolver.BuiltApImage],
    validator_by_variant: Mapping[ValidatorVariant, pathlib.Path],
    cbfstool_path: pathlib.Path,
    ro_uris_by_model: Mapping[str, tuple[str, ...]],
    tarball_path_by_uri: Mapping[str, pathlib.Path | None],
    work_directory: pathlib.Path,
    cpus: int,
    locale: str,
) -> tuple[UiCheckResult, ...]:
    """Executes per-model UI validation in parallel across a thread pool.

    Args:
        active_images: Non-headless built AP images to validate.
        validator_by_variant: Compiled validator binary per Kconfig variant.
        cbfstool_path: Path to ``cbfstool``.
        ro_uris_by_model: Shipped RO tarball URIs keyed by model.
        tarball_path_by_uri: Local downloaded tarball paths keyed by URI.
        work_directory: Root scratch directory.
        cpus: Maximum parallel workers.
        locale: Locale code or ``"all"``.

    Returns:
        Combined tuple of validation results across all models.
    """
    all_results: list[UiCheckResult] = []
    max_workers = min(max(1, cpus), len(active_images))
    with futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        image_and_future = [
            (
                image,
                executor.submit(
                    _validate_single_model,
                    image,
                    validator_by_variant[
                        ValidatorVariant(
                            detachable=image.ui_config.detachable,
                            physical_presence_keyboard=(
                                image.ui_config.physical_presence_keyboard
                            ),
                        )
                    ],
                    cbfstool_path,
                    ro_uris_by_model.get(image.model, ()),
                    tarball_path_by_uri,
                    work_directory
                    / f"model_{index}_{image.target}_{image.model}",
                    locale,
                ),
            )
            for index, image in enumerate(active_images)
        ]
        for image, future in image_and_future:
            try:
                all_results.extend(future.result())
            except Exception as error:  # pylint: disable=broad-exception-caught
                all_results.append(
                    UiCheckResult(
                        target=image.target,
                        model=image.model,
                        check_name="worker",
                        passed=False,
                        summary=f"Unexpected validation error: {error}",
                    )
                )
    return tuple(all_results)


def _collect_needed_uris(
    active_images: Sequence[ro_uri_resolver.BuiltApImage],
    ro_uris_by_model: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """Collects all shipped RO tarball URIs referenced by ``active_images``.

    Args:
        active_images: Non-headless built AP images to validate.
        ro_uris_by_model: Shipped RO tarball URIs keyed by model.

    Returns:
        Tuple of URIs needed for downloading.
    """
    needed_uris: list[str] = []
    for image in active_images:
        needed_uris.extend(ro_uris_by_model.get(image.model, ()))
    return tuple(needed_uris)


def run_ui_rointerop_tests(
    firmware_targets: Sequence[str],
    checkout_root: pathlib.Path,
    cpus: int = 1,
    warn_only: bool = True,
    build_root: pathlib.Path = pathlib.Path("/build"),
    locale: str = "all",
    results_output_path: pathlib.Path | None = None,
) -> int:
    """Validates Depthcharge UI RO/RW asset compatibility for built AP targets.

    Args:
        firmware_targets: Target/board names built in ``build_root``.
        checkout_root: Root directory of the ChromeOS checkout.
        cpus: Parallel worker count for compiling and running validators.
        warn_only: When True, logs UI mismatches as warnings and returns ``0``.
        build_root: Sysroot parent directory containing ``<target>/firmware``.
        locale: Locale code to check, or ``"all"`` for every RO locale.
        results_output_path: Optional JSON report destination; defaults to
            ``<checkout_root>/src/platform/rules_cros_firmware/ap/
            ui_rointerop_results.json``.

    Returns:
        ``0`` if all checks pass, are skipped cleanly, or ``warn_only`` is True;
        ``1`` if any check fails when ``warn_only`` is False.
    """
    report_path = results_output_path or (
        checkout_root / _RESULTS_RELATIVE_PATH
    )
    report_path.unlink(missing_ok=True)

    validate_source = (
        checkout_root
        / "src"
        / "platform"
        / "depthcharge"
        / "screenshot"
        / "validate.c"
    )
    if not validate_source.is_file():
        logging.info(
            "Depthcharge validate-screenshot target absent; skipping UI "
            "RO-interop check."
        )
        return 0

    cbfstool_binary = shutil.which("cbfstool")
    if not cbfstool_binary:
        logging.warning("cbfstool not found in PATH; skipping UI check.")
        missing_tool = UiCheckResult(
            target="all",
            model="all",
            check_name="missing-cbfstool",
            passed=False,
            summary="cbfstool not found in PATH",
        )
        _write_results_report(
            (missing_tool,), warn_only=warn_only, output_path=report_path
        )
        return 0 if warn_only else 1
    cbfstool_path = pathlib.Path(cbfstool_binary)

    all_images = ro_uri_resolver.discover_built_ap_images(
        firmware_targets, build_root=build_root
    )
    active_images = tuple(
        image for image in all_images if not image.ui_config.headless
    )
    if not active_images:
        logging.info("No non-headless AP images found; skipping UI check.")
        return 0

    ro_uris_by_model = ro_uri_resolver.load_shipped_ro_uris_by_model(
        checkout_root
    )
    needed_uris = _collect_needed_uris(active_images, ro_uris_by_model)
    variants = [
        ValidatorVariant(
            detachable=image.ui_config.detachable,
            physical_presence_keyboard=(
                image.ui_config.physical_presence_keyboard
            ),
        )
        for image in active_images
    ]

    with tempfile.TemporaryDirectory(
        prefix="ui_rointerop_"
    ) as temporary_directory:
        work_directory = pathlib.Path(temporary_directory)
        try:
            validator_by_variant = _build_validators(
                checkout_root, variants, work_directory, cpus
            )
        except subprocess.CalledProcessError as error:
            logging.warning(
                "Failed to build Depthcharge UI validator: %s", error
            )
            build_failure = UiCheckResult(
                target="all",
                model="all",
                check_name="build-validator",
                passed=False,
                summary=f"Failed to build Depthcharge UI validator: {error}",
            )
            _write_results_report(
                (build_failure,), warn_only=warn_only, output_path=report_path
            )
            return 0 if warn_only else 1

        tarball_path_by_uri = _download_unique_ro_tarballs(
            needed_uris, work_directory / "ro_cache"
        )
        all_results = _run_model_pool(
            active_images,
            validator_by_variant,
            cbfstool_path,
            ro_uris_by_model,
            tarball_path_by_uri,
            work_directory,
            cpus,
            locale,
        )

    _write_results_report(
        all_results, warn_only=warn_only, output_path=report_path
    )
    return _log_results(all_results, warn_only=warn_only)
