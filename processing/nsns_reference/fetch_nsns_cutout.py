#!/usr/bin/env python3
"""Fetch NSNS HiPS cutouts in the same geometry as a plate-solved FITS image."""

from __future__ import annotations

import argparse
import copy
import json
import logging
import math
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS
from astropy.wcs.utils import proj_plane_pixel_scales

try:
    from astroquery.hips2fits import hips2fits
except ModuleNotFoundError:  # pragma: no cover - exercised through get_hips2fits
    hips2fits = None

LOGGER = logging.getLogger("nsns_reference")
DEFAULT_HIPS2FITS_SERVER = "https://alasky.cds.unistra.fr/hips-image-services/hips2fits"
NSNS_DEC_LIMIT_DEG = -16.0
SHO_FILTERS = ("S", "H", "O")
DEFAULT_WCS_TOLERANCE_ARCSEC = 1.0
DEFAULT_MAX_QUERY_PIXELS = 10_000_000
DEFAULT_QUERY_RETRIES = 2


@dataclass(frozen=True)
class FilterInfo:
    filter_name: str
    label: str
    hips_id: str
    units: str


@dataclass(frozen=True)
class WcsInfo:
    wcs: WCS
    width: int
    height: int
    center_ra_deg: float
    center_dec_deg: float
    footprint: list[tuple[float, float]]
    pixel_scale_arcsec: float
    has_sip: bool
    min_dec_deg: float
    max_dec_deg: float
    inside_nsns_coverage: bool


@dataclass(frozen=True)
class ChannelResult:
    info: FilterInfo
    data: np.ndarray
    header: fits.Header
    finite_fraction: float
    finite_min: float
    finite_median: float
    finite_max: float


FILTERS: dict[str, FilterInfo] = {
    "S": FilterInfo(
        filter_name="S",
        label="[SII]",
        hips_id="simg.de/P/NSNS/DR0_2/sii",
        units="Rayleigh",
    ),
    "H": FilterInfo(
        filter_name="H",
        label="H-alpha",
        hips_id="simg.de/P/NSNS/DR0_2/halpha",
        units="Rayleigh",
    ),
    "O": FilterInfo(
        filter_name="O",
        label="[OIII]",
        hips_id="simg.de/P/NSNS/DR0_2/oiii",
        units="Rayleigh",
    ),
}


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format="%(levelname)s: %(message)s",
        stream=sys.stdout,
        force=True,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Fetch Northern Sky Narrowband Survey FITS HiPS data in the exact WCS/shape "
            "of a plate-solved 2D FITS image or 3-plane FITS cube. Defaults to a three-plane SHO output."
        )
    )
    parser.add_argument("input", type=Path, help="Plate-solved 2D FITS image or 3-plane cube defining the geometry.")
    parser.add_argument("output", type=Path, help="Output FITS path.")
    parser.add_argument(
        "--filter",
        choices=SHO_FILTERS,
        help="Write only one channel: S=[SII], H=H-alpha, O=[OIII]. Default writes SHO.",
    )
    parser.add_argument(
        "--server",
        default=DEFAULT_HIPS2FITS_SERVER,
        help=f"HiPS2FITS server URL (default: {DEFAULT_HIPS2FITS_SERVER})",
    )
    parser.add_argument(
        "--min-coverage-fraction",
        type=float,
        default=0.95,
        help="Minimum finite output fraction required per channel (default: 0.95).",
    )
    parser.add_argument(
        "--allow-partial-coverage",
        action="store_true",
        help="Warn instead of failing when NSNS declination or finite-coverage checks fail.",
    )
    parser.add_argument("--timeout", type=float, default=120.0, help="Astroquery timeout in seconds (default: 120).")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite an existing output FITS.")
    parser.add_argument(
        "--max-query-pixels",
        type=int,
        default=DEFAULT_MAX_QUERY_PIXELS,
        help=(
            "Maximum pixels per HiPS2FITS request before tiling; smaller values can be more reliable "
            f"(default: {DEFAULT_MAX_QUERY_PIXELS})."
        ),
    )
    parser.add_argument(
        "--query-retries",
        type=int,
        default=DEFAULT_QUERY_RETRIES,
        help=f"Retries per HiPS2FITS tile after transient request failures (default: {DEFAULT_QUERY_RETRIES}).",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        help="Python logging level emitted to stdout (default: INFO).",
    )
    return parser.parse_args(argv)


def selected_filters(filter_name: str | None) -> tuple[FilterInfo, ...]:
    if filter_name:
        return (FILTERS[filter_name],)
    return tuple(FILTERS[name] for name in SHO_FILTERS)


def open_input_geometry(path: Path) -> tuple[fits.Header, tuple[int, int], WCS]:
    if not path.exists():
        raise FileNotFoundError(f"Input FITS does not exist: {path}")
    with fits.open(path, memmap=True) as hdul:
        header = hdul[0].header.copy()

    naxis = int(header.get("NAXIS", 0))
    if naxis <= 0:
        raise ValueError(f"{path} has no primary image data")
    if naxis == 2:
        pass
    elif naxis == 3 and int(header.get("NAXIS3", 0)) == 3:
        LOGGER.info("Input is a 3-plane FITS cube; using spatial axes for NSNS geometry")
    else:
        shape = tuple(int(header.get(f"NAXIS{axis}", 0)) for axis in range(naxis, 0, -1))
        raise ValueError(f"{path} must be a 2D FITS image or 3-plane FITS cube; got shape {shape}")

    width = int(header.get("NAXIS1", 0))
    height = int(header.get("NAXIS2", 0))
    if height <= 0 or width <= 0:
        raise ValueError(f"{path} has invalid image dimensions: {width}x{height}")
    wcs = WCS(header, naxis=[1, 2]) if naxis == 3 else WCS(header)
    try:
        wcs.array_shape = (height, width)
    except Exception:
        LOGGER.debug("Could not set WCS array_shape", exc_info=True)
    return header, (height, width), wcs


def _finite_world(wcs: WCS, pixels: Iterable[tuple[float, float]]) -> np.ndarray:
    pixel_array = np.array(list(pixels), dtype=np.float64)
    world = wcs.pixel_to_world_values(pixel_array[:, 0], pixel_array[:, 1])
    coords = np.column_stack(world)
    if coords.shape[1] < 2:
        raise ValueError("WCS did not produce two celestial coordinates")
    return coords[:, :2]


def validate_wcs(wcs: WCS, shape: tuple[int, int]) -> WcsInfo:
    height, width = shape
    celestial = wcs.celestial
    if celestial.pixel_n_dim != 2 or celestial.world_n_dim != 2:
        raise ValueError("Input FITS does not contain a usable 2D celestial WCS")
    try:
        celestial.array_shape = (height, width)
    except Exception:
        LOGGER.debug("Could not set celestial WCS array_shape", exc_info=True)

    center_pixel = ((width - 1) / 2.0, (height - 1) / 2.0)
    footprint_pixels = [
        (0.0, 0.0),
        (float(width - 1), 0.0),
        (float(width - 1), float(height - 1)),
        (0.0, float(height - 1)),
    ]
    all_pixels = [center_pixel, *footprint_pixels]
    world = _finite_world(celestial, all_pixels)
    if not np.isfinite(world).all():
        raise ValueError("Input WCS maps center/corners to non-finite sky coordinates")

    try:
        scales_deg = np.asarray(proj_plane_pixel_scales(celestial), dtype=np.float64)
    except Exception as exc:  # pragma: no cover - astropy version dependent error type
        raise ValueError(f"Could not determine WCS pixel scale: {exc}") from exc
    if scales_deg.size < 2 or not np.isfinite(scales_deg).all() or np.any(scales_deg <= 0.0):
        raise ValueError("Input WCS has invalid or zero pixel scale")
    pixel_scale_arcsec = float(np.mean(scales_deg[:2]) * 3600.0)

    center_ra, center_dec = (float(world[0, 0]), float(world[0, 1]))
    footprint = [(float(ra), float(dec)) for ra, dec in world[1:]]
    dec_values = [dec for _, dec in footprint]
    min_dec = float(min(dec_values))
    max_dec = float(max(dec_values))
    return WcsInfo(
        wcs=celestial,
        width=width,
        height=height,
        center_ra_deg=center_ra,
        center_dec_deg=center_dec,
        footprint=footprint,
        pixel_scale_arcsec=pixel_scale_arcsec,
        has_sip=wcs.sip is not None,
        min_dec_deg=min_dec,
        max_dec_deg=max_dec,
        inside_nsns_coverage=min_dec >= NSNS_DEC_LIMIT_DEG,
    )


def _coverage_stats(data: np.ndarray) -> tuple[float, float, float, float]:
    finite = np.isfinite(data)
    finite_fraction = float(finite.mean()) if data.size else 0.0
    finite_values = np.asarray(data[finite], dtype=np.float64)
    if finite_values.size == 0:
        return finite_fraction, math.nan, math.nan, math.nan
    return (
        finite_fraction,
        float(np.min(finite_values)),
        float(np.median(finite_values)),
        float(np.max(finite_values)),
    )


def _extract_primary_result(result) -> tuple[np.ndarray, fits.Header]:
    if isinstance(result, fits.HDUList):
        hdu = result[0]
    elif isinstance(result, fits.PrimaryHDU):
        hdu = result
    else:
        raise TypeError(f"Unexpected HiPS2FITS result type: {type(result)!r}")
    if hdu.data is None:
        raise ValueError("HiPS2FITS returned no image data")
    return np.asarray(hdu.data, dtype=np.float32), hdu.header.copy()


def _iter_tiles(shape: tuple[int, int], max_pixels: int) -> Iterable[tuple[int, int, int, int]]:
    if max_pixels <= 0:
        raise ValueError("--max-query-pixels must be positive")
    height, width = shape
    if height * width <= max_pixels:
        yield 0, height, 0, width
        return

    if width <= max_pixels:
        tile_width = width
    else:
        tile_width = max(1, int(math.sqrt(max_pixels)))
    tile_height = max(1, min(height, max_pixels // tile_width))

    for y0 in range(0, height, tile_height):
        y1 = min(height, y0 + tile_height)
        for x0 in range(0, width, tile_width):
            x1 = min(width, x0 + tile_width)
            yield y0, y1, x0, x1


def _tile_wcs(wcs: WCS, x0: int, y0: int, shape: tuple[int, int]) -> WCS:
    tile = copy.deepcopy(wcs)
    tile.wcs.crpix = np.asarray(tile.wcs.crpix, dtype=np.float64) - np.array([x0, y0], dtype=np.float64)
    if tile.sip is not None:
        sip = tile.sip
        tile.sip = type(sip)(
            sip.a,
            sip.b,
            sip.ap,
            sip.bp,
            np.asarray(sip.crpix, dtype=np.float64) - np.array([x0, y0], dtype=np.float64),
        )
    tile.array_shape = shape
    return tile


def _query_hips2fits(client, info: FilterInfo, wcs: WCS, retries: int) -> tuple[np.ndarray, fits.Header]:
    if retries < 0:
        raise ValueError("--query-retries cannot be negative")
    for attempt in range(retries + 1):
        try:
            result = _query_with_wcs_relaxed(client, info, wcs)
            return _extract_primary_result(result)
        except Exception as exc:
            if attempt >= retries:
                raise
            wait_seconds = min(30.0, 2.0**attempt)
            LOGGER.warning(
                "%s HiPS2FITS request failed on attempt %d/%d: %s; retrying in %.0f s",
                info.filter_name,
                attempt + 1,
                retries + 1,
                exc,
                wait_seconds,
            )
            LOGGER.debug("Detailed HiPS2FITS request failure", exc_info=True)
            time.sleep(wait_seconds)
    raise RuntimeError("unreachable HiPS2FITS retry state")


def _query_with_wcs_relaxed(client, info: FilterInfo, wcs: WCS):
    if not (hasattr(client, "_request") and hasattr(client, "_parse_result")):
        return client.query_with_wcs(hips=info.hips_id, wcs=wcs, format="fits")

    header = wcs.to_header(relax=True)
    if wcs.pixel_shape is not None:
        width, height = wcs.pixel_shape
    elif wcs.array_shape is not None:
        height, width = wcs.array_shape
    else:
        raise AttributeError("The WCS passed does not contain the size of the pixel image")
    header["NAXIS1"] = int(width)
    header["NAXIS2"] = int(height)

    payload = {
        "wcs": json.dumps(dict(header.items())),
        "min_cut": "0.5%",
        "max_cut": "99.5%",
        "cmap": "Greys_r",
        "stretch": "linear",
        "hips": info.hips_id,
        "format": "fits",
    }
    response = client._request(
        method="GET",
        url=client.server,
        data=None,
        cache=False,
        timeout=getattr(client, "timeout", None),
        params=payload,
    )
    return client._parse_result(response, verbose=False, format="fits")


def _fetch_channel_data(
    info: FilterInfo,
    wcs: WCS,
    client,
    max_query_pixels: int,
    query_retries: int,
) -> tuple[np.ndarray, fits.Header]:
    shape = wcs.array_shape
    if shape is None:
        raise ValueError("Requested WCS is missing array_shape")
    height, width = (int(shape[0]), int(shape[1]))
    total_pixels = height * width
    if total_pixels <= max_query_pixels:
        return _query_hips2fits(client, info, wcs, query_retries)

    tiles = list(_iter_tiles((height, width), max_query_pixels))
    LOGGER.info(
        "%s request has %d pixels; splitting into %d HiPS2FITS tiles of at most %d pixels",
        info.filter_name,
        total_pixels,
        len(tiles),
        max_query_pixels,
    )
    data = np.full((height, width), np.nan, dtype=np.float32)
    for tile_index, (y0, y1, x0, x1) in enumerate(tiles, start=1):
        tile_shape = (y1 - y0, x1 - x0)
        LOGGER.info(
            "Fetching %s tile %d/%d: x=%d:%d y=%d:%d",
            info.filter_name,
            tile_index,
            len(tiles),
            x0,
            x1,
            y0,
            y1,
        )
        tile_wcs = _tile_wcs(wcs, x0, y0, tile_shape)
        tile_data, tile_header = _query_hips2fits(client, info, tile_wcs, query_retries)
        if tile_data.shape != tile_shape:
            raise ValueError(
                f"{info.filter_name} tile {tile_index} shape {tile_data.shape} does not match expected {tile_shape}"
            )
        max_sep = max_footprint_separation_arcsec(tile_wcs, WCS(tile_header), tile_shape)
        if math.isfinite(max_sep) and max_sep > DEFAULT_WCS_TOLERANCE_ARCSEC:
            raise ValueError(
                f"{info.filter_name} tile {tile_index} returned WCS differs by {max_sep:.3f} arcsec"
            )
        data[y0:y1, x0:x1] = tile_data
    return data, wcs.to_header(relax=True)


def fetch_channel(
    info: FilterInfo,
    wcs: WCS,
    server: str,
    timeout: float,
    max_query_pixels: int,
    query_retries: int,
) -> ChannelResult:
    LOGGER.info("Fetching %s from %s", info.label, info.hips_id)
    client = get_hips2fits()
    previous_server = getattr(client, "server", None)
    previous_timeout = getattr(client, "timeout", None)
    previous_timeout_upper = getattr(client, "TIMEOUT", None)
    client.server = server
    if hasattr(client, "timeout"):
        client.timeout = timeout
    if hasattr(client, "TIMEOUT"):
        client.TIMEOUT = timeout
    try:
        data, header = _fetch_channel_data(info, wcs, client, max_query_pixels, query_retries)
    finally:
        if previous_server is not None:
            client.server = previous_server
        if previous_timeout is not None and hasattr(client, "timeout"):
            client.timeout = previous_timeout
        if previous_timeout_upper is not None and hasattr(client, "TIMEOUT"):
            client.TIMEOUT = previous_timeout_upper

    finite_fraction, finite_min, finite_median, finite_max = _coverage_stats(data)
    return ChannelResult(
        info=info,
        data=data,
        header=header,
        finite_fraction=finite_fraction,
        finite_min=finite_min,
        finite_median=finite_median,
        finite_max=finite_max,
    )


def get_hips2fits():
    global hips2fits
    if hips2fits is not None:
        return hips2fits
    try:
        from astroquery.hips2fits import hips2fits as imported_hips2fits
    except ModuleNotFoundError as exc:
        raise RuntimeError("astroquery is required for NSNS HiPS2FITS queries; install project requirements") from exc
    hips2fits = imported_hips2fits
    return hips2fits


def verify_channel(
    channel: ChannelResult,
    requested_wcs: WCS,
    expected_shape: tuple[int, int],
    min_coverage_fraction: float,
    allow_partial_coverage: bool,
) -> None:
    if channel.data.shape != expected_shape:
        raise ValueError(
            f"{channel.info.filter_name} cutout shape {channel.data.shape} does not match input shape {expected_shape}"
        )
    if channel.finite_fraction < min_coverage_fraction:
        message = (
            f"{channel.info.filter_name} finite coverage {channel.finite_fraction:.4f} is below "
            f"required {min_coverage_fraction:.4f}"
        )
        if allow_partial_coverage:
            LOGGER.warning(message)
        else:
            raise ValueError(message)
    max_sep = max_footprint_separation_arcsec(requested_wcs, WCS(channel.header), expected_shape)
    if math.isfinite(max_sep) and max_sep > DEFAULT_WCS_TOLERANCE_ARCSEC:
        raise ValueError(
            f"{channel.info.filter_name} returned WCS differs from requested footprint by {max_sep:.3f} arcsec"
        )


def max_footprint_separation_arcsec(requested_wcs: WCS, returned_wcs: WCS, shape: tuple[int, int]) -> float:
    height, width = shape
    pixels = [
        ((width - 1) / 2.0, (height - 1) / 2.0),
        (0.0, 0.0),
        (float(width - 1), 0.0),
        (float(width - 1), float(height - 1)),
        (0.0, float(height - 1)),
    ]
    requested = _finite_world(requested_wcs.celestial, pixels)
    returned = _finite_world(returned_wcs.celestial, pixels)
    if not np.isfinite(requested).all() or not np.isfinite(returned).all():
        return math.inf
    dra = (requested[:, 0] - returned[:, 0]) * np.cos(np.deg2rad(requested[:, 1]))
    ddec = requested[:, 1] - returned[:, 1]
    return float(np.max(np.hypot(dra, ddec)) * 3600.0)


def output_header(
    input_path: Path,
    input_header: fits.Header,
    wcs_info: WcsInfo,
    channels: list[ChannelResult],
    mode: str,
    server: str,
) -> fits.Header:
    header = wcs_info.wcs.to_header(relax=True)
    for key in ("BZERO", "BSCALE", "BLANK", "DATAMIN", "DATAMAX"):
        header.pop(key, None)
    header["BUNIT"] = ("Rayleigh", "Intensity units")
    header["NSNSMODE"] = (mode, "NSNS output mode")
    header["NSNSREL"] = ("DR0.2", "NSNS data release")
    header["NSNSSRC"] = ("NSNS", "Reference source")
    header["NSNSUTC"] = (datetime.now(timezone.utc).isoformat(timespec="seconds"), "UTC creation time")
    header["NSNSSRV"] = server[:60]
    header["SRCFILE"] = (input_path.name[:68], "Input FITS filename")
    source_name = str(input_header.get("FILENAME", ""))
    if source_name:
        header["SRCNAME"] = (source_name[:68], "Input FITS FILENAME card")

    for idx, channel in enumerate(channels, start=1):
        prefix = f"NSNS{idx}"
        header[f"{prefix}FLT"] = (channel.info.filter_name, "NSNS plane/filter")
        header[f"{prefix}HIP"] = (channel.info.hips_id[:68], "NSNS HiPS ID")
        header[f"{prefix}COV"] = (channel.finite_fraction, "Finite pixel fraction")
        header[f"{prefix}MED"] = (channel.finite_median, "Median finite intensity")
    if mode == "SHO":
        header["NSNSORD"] = ("S,H,O", "Plane order")
    return header


def assemble_output(channels: list[ChannelResult]) -> tuple[np.ndarray, str]:
    if len(channels) == 1:
        return channels[0].data.astype(np.float32, copy=False), f"single-{channels[0].info.filter_name}"
    planes = [channel.data.astype(np.float32, copy=False) for channel in channels]
    return np.stack(planes, axis=0), "SHO"


def write_output(path: Path, data: np.ndarray, header: fits.Header, overwrite: bool) -> None:
    if path.exists() and not overwrite:
        raise FileExistsError(f"Output already exists: {path} (pass --overwrite)")
    path.parent.mkdir(parents=True, exist_ok=True)
    fits.writeto(path, data.astype(np.float32, copy=False), header=header, overwrite=overwrite)


def log_summary(
    input_path: Path,
    output_path: Path,
    wcs_info: WcsInfo,
    channels: list[ChannelResult],
    mode: str,
    elapsed_seconds: float,
) -> None:
    LOGGER.info("Input: %s", input_path)
    LOGGER.info("Output: %s", output_path)
    LOGGER.info("Mode: %s", mode)
    LOGGER.info("Geometry: %dx%d, %.4f arcsec/px", wcs_info.width, wcs_info.height, wcs_info.pixel_scale_arcsec)
    LOGGER.info("Center: RA %.8f deg, Dec %.8f deg", wcs_info.center_ra_deg, wcs_info.center_dec_deg)
    LOGGER.info("Declination range: %.4f .. %.4f deg", wcs_info.min_dec_deg, wcs_info.max_dec_deg)
    LOGGER.info("SIP distortion in input header: %s", "yes" if wcs_info.has_sip else "no")
    for channel in channels:
        LOGGER.info(
            "%s %s: coverage %.4f, min %.6g, median %.6g, max %.6g, HiPS %s",
            channel.info.filter_name,
            channel.info.label,
            channel.finite_fraction,
            channel.finite_min,
            channel.finite_median,
            channel.finite_max,
            channel.info.hips_id,
        )
    LOGGER.info("Completed NSNS cutout in %.2f s", elapsed_seconds)


def run(args: argparse.Namespace) -> int:
    start = time.perf_counter()
    header, shape, wcs = open_input_geometry(args.input)
    wcs_info = validate_wcs(wcs, shape)
    if not wcs_info.inside_nsns_coverage:
        message = (
            f"Input footprint reaches Dec {wcs_info.min_dec_deg:.4f} deg, below NSNS limit "
            f"{NSNS_DEC_LIMIT_DEG:.1f} deg"
        )
        if args.allow_partial_coverage:
            LOGGER.warning(message)
        else:
            raise ValueError(message)

    channels: list[ChannelResult] = []
    for filter_info in selected_filters(args.filter):
        channel = fetch_channel(
            filter_info,
            wcs_info.wcs,
            args.server,
            args.timeout,
            args.max_query_pixels,
            args.query_retries,
        )
        verify_channel(channel, wcs_info.wcs, shape, args.min_coverage_fraction, args.allow_partial_coverage)
        channels.append(channel)

    output_data, mode = assemble_output(channels)
    out_header = output_header(args.input, header, wcs_info, channels, mode, args.server)
    write_output(args.output, output_data, out_header, args.overwrite)
    log_summary(args.input, args.output, wcs_info, channels, mode, time.perf_counter() - start)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    configure_logging(args.log_level)
    try:
        return run(args)
    except Exception as exc:
        LOGGER.error("%s", exc)
        if args.log_level == "DEBUG":
            LOGGER.exception("Detailed failure")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
