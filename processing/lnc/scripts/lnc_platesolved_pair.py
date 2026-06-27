#!/usr/bin/env python3
"""Plate-solved wide-field local normalization correction for one image pair."""

from __future__ import annotations

import argparse
import math
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from astropy import units as u
from astropy.coordinates import FK4, FK5, ICRS, SkyCoord
from astropy.io import fits
from astropy.wcs import FITSFixedWarning, WCS
from astropy.wcs.utils import proj_plane_pixel_scales
from scipy.ndimage import map_coordinates

from lnc_registered_pair import (
    LNC_BINARY,
    StepTimer,
    append_history_chunks,
    apply_output_format,
    build_mask,
    choose_pipeline_value_scale,
    compact_json_for_history,
    default_diag_dir,
    ensure_binary,
    find_siril_path,
    format_seconds,
    log,
    normalize_core_diagnostics,
    normalize_input_path,
    parse_siril_script_report,
    parse_star_list,
    preserve_header_and_add_lnc_metadata,
    read_json_if_exists,
    read_shape,
    remove_data_scaling_cards,
    run_findstar,
    run_siril,
    siril_quote,
    write_intermediate_masked_fits,
    write_wrapper_report,
)


DEFAULT_REPROJECT_TILE_PIXELS = 2_000_000


@dataclass(frozen=True)
class WcsInfo:
    path: Path
    width: int
    height: int
    wcs: WCS
    has_sip: bool
    pixel_scale_arcsec: float
    radesys: str | None


def read_image_and_header(path: Path) -> tuple[np.ndarray, fits.Header]:
    with fits.open(path, memmap=False) as hdul:
        data = hdul[0].data
        if data is None or data.ndim != 2:
            raise ValueError(f"{path} is not a 2D FITS image")
        return np.asarray(data, dtype=np.float32), hdul[0].header.copy()


def read_celestial_wcs(path: Path) -> WcsInfo:
    with fits.open(path, memmap=False) as hdul:
        data = hdul[0].data
        header = hdul[0].header.copy()
    if data is None or data.ndim != 2:
        raise ValueError(f"{path} is not a 2D FITS image")
    height, width = int(data.shape[0]), int(data.shape[1])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FITSFixedWarning)
        wcs = WCS(header)
    celestial = wcs.celestial
    if celestial.pixel_n_dim != 2 or celestial.world_n_dim != 2 or not celestial.has_celestial:
        raise ValueError(f"{path} does not contain a usable 2D celestial WCS")
    try:
        celestial.array_shape = (height, width)
    except Exception:
        pass

    xs = np.array([0.0, width - 1.0, width - 1.0, 0.0, (width - 1.0) / 2.0], dtype=np.float64)
    ys = np.array([0.0, 0.0, height - 1.0, height - 1.0, (height - 1.0) / 2.0], dtype=np.float64)
    world = celestial.all_pix2world(xs, ys, 0)
    coords = np.column_stack(world)
    if coords.shape[1] < 2 or not np.isfinite(coords[:, :2]).all():
        raise ValueError(f"{path} WCS maps image corners/center to non-finite sky coordinates")

    try:
        scales_deg = np.asarray(proj_plane_pixel_scales(celestial), dtype=np.float64)
    except Exception as exc:  # pragma: no cover - astropy version dependent error type
        raise ValueError(f"Could not determine WCS pixel scale for {path}: {exc}") from exc
    if scales_deg.size < 2 or not np.isfinite(scales_deg[:2]).all() or np.any(scales_deg[:2] <= 0.0):
        raise ValueError(f"{path} WCS has invalid pixel scale")

    radesys = header.get("RADESYS") or header.get("RADECSYS")
    return WcsInfo(
        path=path,
        width=width,
        height=height,
        wcs=celestial,
        has_sip=wcs.sip is not None,
        pixel_scale_arcsec=float(np.mean(scales_deg[:2]) * 3600.0),
        radesys=str(radesys).strip().upper() if radesys else None,
    )


def _frame_from_radesys(radesys: str | None):
    if radesys in (None, "", "ICRS"):
        return ICRS()
    if radesys == "FK5":
        return FK5(equinox="J2000")
    if radesys == "FK4":
        return FK4(equinox="B1950")
    return ICRS()


def transform_world_frame(
    ra_deg: np.ndarray,
    dec_deg: np.ndarray,
    *,
    source_radesys: str | None,
    target_radesys: str | None,
) -> tuple[np.ndarray, np.ndarray]:
    if (source_radesys or "ICRS") == (target_radesys or "ICRS"):
        return ra_deg, dec_deg
    source_frame = _frame_from_radesys(source_radesys)
    target_frame = _frame_from_radesys(target_radesys)
    sky = SkyCoord(ra=ra_deg * u.deg, dec=dec_deg * u.deg, frame=source_frame)
    transformed = sky.transform_to(target_frame)
    return np.asarray(transformed.ra.deg, dtype=np.float64), np.asarray(transformed.dec.deg, dtype=np.float64)


def iter_tiles(shape: tuple[int, int], max_pixels: int) -> Iterator[tuple[int, int, int, int]]:
    if max_pixels <= 0:
        raise ValueError("--reproject-tile-pixels must be positive")
    height, width = shape
    if height * width <= max_pixels:
        yield 0, height, 0, width
        return
    tile_width = width if width <= max_pixels else max(1, int(math.sqrt(max_pixels)))
    tile_height = max(1, min(height, max_pixels // tile_width))
    for y0 in range(0, height, tile_height):
        y1 = min(height, y0 + tile_height)
        for x0 in range(0, width, tile_width):
            x1 = min(width, x0 + tile_width)
            yield y0, y1, x0, x1


def reproject_reference_to_target_grid(
    reference_data: np.ndarray,
    reference_wcs: WcsInfo,
    target_wcs: WcsInfo,
    *,
    tile_pixels: int = DEFAULT_REPROJECT_TILE_PIXELS,
) -> tuple[np.ndarray, dict[str, float | int]]:
    if reference_data.ndim != 2:
        raise ValueError("Reference data must be 2D")
    if reference_data.shape != (reference_wcs.height, reference_wcs.width):
        raise ValueError("Reference data shape does not match reference WCS info")

    out = np.full((target_wcs.height, target_wcs.width), np.nan, dtype=np.float32)
    finite_world_failures = 0
    out_of_bounds = 0
    sampled_pixels = 0
    for y0, y1, x0, x1 in iter_tiles(out.shape, tile_pixels):
        yy, xx = np.mgrid[y0:y1, x0:x1]
        flat_x = xx.astype(np.float64, copy=False).ravel()
        flat_y = yy.astype(np.float64, copy=False).ravel()
        ra, dec = target_wcs.wcs.all_pix2world(flat_x, flat_y, 0)
        ra = np.asarray(ra, dtype=np.float64)
        dec = np.asarray(dec, dtype=np.float64)
        ra, dec = transform_world_frame(
            ra,
            dec,
            source_radesys=target_wcs.radesys,
            target_radesys=reference_wcs.radesys,
        )
        try:
            ref_x, ref_y = reference_wcs.wcs.all_world2pix(ra, dec, 0, quiet=True)
        except TypeError:  # pragma: no cover - older astropy compatibility
            ref_x, ref_y = reference_wcs.wcs.all_world2pix(ra, dec, 0)
        ref_x = np.asarray(ref_x, dtype=np.float64)
        ref_y = np.asarray(ref_y, dtype=np.float64)
        valid = (
            np.isfinite(ref_x)
            & np.isfinite(ref_y)
            & (ref_x >= 0.0)
            & (ref_x <= reference_wcs.width - 1.0)
            & (ref_y >= 0.0)
            & (ref_y <= reference_wcs.height - 1.0)
        )
        finite_world_failures += int((~np.isfinite(ref_x) | ~np.isfinite(ref_y)).sum())
        out_of_bounds += int((np.isfinite(ref_x) & np.isfinite(ref_y) & ~valid).sum())
        safe_x = np.where(valid, ref_x, 0.0)
        safe_y = np.where(valid, ref_y, 0.0)
        sampled = map_coordinates(
            reference_data,
            np.vstack([safe_y, safe_x]),
            order=1,
            mode="constant",
            cval=np.nan,
            prefilter=False,
        ).astype(np.float32)
        sampled[~valid] = np.nan
        out[y0:y1, x0:x1] = sampled.reshape(y1 - y0, x1 - x0)
        sampled_pixels += int(valid.sum())

    finite = np.isfinite(out)
    stats = {
        "width": target_wcs.width,
        "height": target_wcs.height,
        "finite_pixels": int(finite.sum()),
        "total_pixels": int(out.size),
        "finite_coverage_fraction": float(finite.mean()) if out.size else 0.0,
        "sampled_pixels": sampled_pixels,
        "nonfinite_inverse_wcs_pixels": finite_world_failures,
        "out_of_reference_bounds_pixels": out_of_bounds,
        "pixel_scale_ratio_target_over_reference": float(
            target_wcs.pixel_scale_arcsec / reference_wcs.pixel_scale_arcsec
        ),
    }
    return out, stats


def robust_reference_scale_factor(reference_in_target_grid: np.ndarray, target_data: np.ndarray) -> dict[str, object]:
    if reference_in_target_grid.shape != target_data.shape:
        raise ValueError("Reference and target arrays must have identical shapes")
    overlap = np.isfinite(reference_in_target_grid) & np.isfinite(target_data)
    ref_values = np.asarray(reference_in_target_grid[overlap], dtype=np.float64)
    target_values = np.asarray(target_data[overlap], dtype=np.float64)
    report: dict[str, object] = {
        "overlap_pixels": int(ref_values.size),
        "fallback": False,
        "fallback_reason": None,
    }
    if ref_values.size == 0:
        report.update({"factor": 1.0, "fallback": True, "fallback_reason": "no finite overlap"})
        return report
    ref_median = float(np.median(ref_values))
    target_median = float(np.median(target_values))
    report["reference_median"] = ref_median
    report["target_median"] = target_median
    if not math.isfinite(target_median) or abs(target_median) < 1e-12:
        report.update({"factor": 1.0, "fallback": True, "fallback_reason": "target median is near zero"})
        return report
    factor = ref_median / target_median
    if not math.isfinite(factor) or abs(factor) < 1e-12:
        report.update({"factor": 1.0, "fallback": True, "fallback_reason": "degenerate median ratio"})
        return report
    report["factor"] = float(factor)
    return report


def write_float_fits(path: Path, data: np.ndarray, header: fits.Header, extra_cards: dict[str, object] | None = None) -> None:
    output_header = header.copy()
    remove_data_scaling_cards(output_header)
    if extra_cards:
        for key, value in extra_cards.items():
            output_header[key] = value
    fits.writeto(path, np.asarray(data, dtype=np.float32), header=output_header, overwrite=True)


def write_nan_filled_copy(source_path: Path, output_path: Path) -> dict[str, float | int]:
    with fits.open(source_path, memmap=False) as hdul:
        data = np.asarray(hdul[0].data, dtype=np.float32).copy()
        header = hdul[0].header.copy()
    finite = np.isfinite(data)
    fill_value = float(np.median(data[finite])) if finite.any() else 0.0
    replaced = int((~finite).sum())
    data[~finite] = fill_value
    header["LNCFILL"] = (fill_value, "NaN fill value for star detection")
    header["LNCNFILL"] = (replaced, "Pixels filled for star detection")
    fits.writeto(output_path, data, header=header, overwrite=True)
    return {"fill_value": fill_value, "filled_pixels": replaced}


def run_siril_platesolve(source: Path, temp_dir: Path, siril_path: str, timeout: float) -> tuple[Path, dict]:
    solved = temp_dir / f"{source.stem}_platesolved.fit"
    shutil.copy2(source, solved)
    commands = (
        "platesolve -force -noflip -distortion",
        "platesolve -force -noflip",
    )
    errors: list[str] = []
    for command in commands:
        script = f"""requires 1.2.0
load {siril_quote(solved)}
{command}
close
"""
        try:
            result = run_siril(
                siril_path,
                temp_dir,
                script,
                context=f"plate solving {source.name} with {command}",
                timeout=timeout,
            )
        except RuntimeError as exc:
            errors.append(str(exc))
            continue
        report = parse_siril_script_report(f"{result.stdout}\n{result.stderr}")
        report["platesolve_command"] = command
        report["platesolved"] = True
        return solved, report
    raise RuntimeError("Siril plate solve failed with all attempted commands:\n" + "\n\n".join(errors))


def ensure_wcs_path(
    *,
    role: str,
    source_fits: Path,
    override_fits: Path | None,
    temp_dir: Path,
    siril_path: str,
    timeout: float,
    assume_solved: bool,
) -> tuple[Path, WcsInfo, dict]:
    if override_fits is not None:
        path = override_fits.expanduser().resolve()
        info = read_celestial_wcs(path)
        return path, info, {"source": "override", "platesolved": False}
    try:
        info = read_celestial_wcs(source_fits)
        return source_fits, info, {"source": "header", "platesolved": False}
    except ValueError as exc:
        if assume_solved or role == "reference":
            raise
        solved, report = run_siril_platesolve(source_fits, temp_dir, siril_path, timeout)
        try:
            info = read_celestial_wcs(solved)
        except ValueError as solved_exc:
            raise ValueError(f"Siril plate solve completed but {solved} has no usable WCS: {solved_exc}") from solved_exc
        report["source"] = "siril"
        report["original_wcs_error"] = str(exc)
        return solved, info, report


def write_plate_solved_metadata(
    *,
    output_path: Path,
    geometry_report: dict,
    scale_report: dict,
    wrapper_report_path: Path,
) -> None:
    with fits.open(output_path, mode="update", memmap=False) as hdul:
        header = hdul[0].header
        header["LNCGEOM"] = ("platesolve", "LNC geometry source")
        header["LNCK"] = (float(scale_report["factor"]), "Reference pre-scale divisor")
        header["LNCCOV"] = (
            float(geometry_report["reprojection"]["finite_coverage_fraction"]),
            "Reprojected reference finite coverage",
        )
        header["LNCRSIP"] = (bool(geometry_report["reference"]["has_sip"]), "Reference WCS has SIP")
        header["LNCTSIP"] = (bool(geometry_report["target"]["has_sip"]), "Target WCS has SIP")
        header.add_history("LNC plate-solved geometry: wide reference reprojected into target grid")
        append_history_chunks(header, "LNC plate report", str(wrapper_report_path))
        append_history_chunks(header, "LNC plate geom", compact_json_for_history(geometry_report))
        append_history_chunks(header, "LNC plate k", compact_json_for_history(scale_report))
        hdul.flush()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run plate-solved wide-field LNC on one reference/target pair.")
    parser.add_argument("reference", type=Path, help="Wide-field photometric reference.")
    parser.add_argument("target", type=Path, help="Narrow target sub to correct.")
    parser.add_argument("output", type=Path, help="Corrected target output FITS.")
    parser.add_argument("--siril-path", type=Path)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--rebuild", action="store_true", help="Rebuild the C normalizer before running.")
    parser.add_argument("--diag-dir", type=Path, help="Diagnostic output directory.")
    parser.add_argument("--platesolve-reference", type=Path, help="Use this already plate-solved reference FITS.")
    parser.add_argument("--platesolve-target", type=Path, help="Use this already plate-solved target FITS.")
    parser.add_argument(
        "--assume-solved",
        action="store_true",
        help="Require existing/override WCS and do not plate-solve missing target WCS.",
    )
    parser.add_argument(
        "--resampler",
        choices=("mapcoord", "reproject"),
        default="mapcoord",
        help="Resampling backend. Only mapcoord is implemented; reproject is reserved.",
    )
    parser.add_argument("--reproject-tile-pixels", type=int, default=DEFAULT_REPROJECT_TILE_PIXELS)
    parser.add_argument(
        "--background-estimator",
        choices=("trimmed-mean", "trimmed-median", "sample-median"),
        default="trimmed-mean",
    )
    parser.add_argument("--save-intermediate-fits", action="store_true")
    parser.add_argument("--output-format", choices=("uint16", "float32"), default="uint16")
    parser.add_argument("--keep-temp", action="store_true")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--grid-spacing", type=int, default=256)
    parser.add_argument("--window-size", type=int, default=512)
    parser.add_argument("--min-samples", type=int, default=4000)
    parser.add_argument("--trim-fraction", type=float, default=0.10)
    parser.add_argument("--scale-min", type=float, default=0.5)
    parser.add_argument("--scale-max", type=float, default=2.0)
    parser.add_argument("--smooth-passes", type=int, default=2)
    parser.add_argument("--min-valid-fraction", type=float, default=0.30)
    parser.add_argument("--sample-patch-size", type=int, default=25)
    parser.add_argument("--sample-stride", type=int, default=32)
    parser.add_argument("--min-patches", type=int, default=8)
    parser.add_argument("--sample-min-valid", type=float, default=0.60)
    parser.add_argument("--sample-reject-k", type=float, default=2.5)
    parser.add_argument("--mask-radius-min", type=float, default=8.0)
    parser.add_argument("--mask-radius-factor", type=float, default=5.0)
    parser.add_argument("--mask-radius-max", type=float, default=50.0)
    parser.add_argument(
        "--saturation-threshold",
        type=float,
        default=65535.0,
        help="Mask pixels at or above this value; use negative value to disable.",
    )
    parser.add_argument("--saturation-dilation", type=int, default=2)
    return parser.parse_args()


def print_summary(
    *,
    output: Path,
    diag_dir: Path,
    timings: dict[str, float],
    mask_stats: dict,
    core_report: dict,
    wrapper_report_path: Path,
    geometry_report: dict,
    scale_report: dict,
) -> None:
    log("")
    log("Plate-solved local normalization complete")
    log(f"  Output:      {output}")
    log(f"  Diagnostics: {diag_dir}")
    log(f"  Report:      {wrapper_report_path}")
    log(
        "  Coverage:    "
        f"{100.0 * float(geometry_report['reprojection']['finite_coverage_fraction']):.2f}%"
    )
    log(f"  Scale factor: {float(scale_report['factor']):.8g}")
    log("")
    log("Mask/star summary:")
    log(f"  Reference stars: {mask_stats['ref_stars']}")
    log(f"  Target stars:    {mask_stats['target_stars']}")
    log(
        "  Masked pixels:   "
        f"{mask_stats['total_masked_pixels']} ({100.0 * float(mask_stats['masked_fraction']):.2f}%)"
    )
    if core_report:
        log("")
        log("Normalization summary:")
        log(
            "  Valid grid:      "
            f"{core_report.get('initial_valid_nodes', '?')}/{core_report.get('total_nodes', '?')} "
            f"({100.0 * float(core_report.get('initial_valid_fraction', 0.0)):.1f}%)"
        )
        log(f"  Scale range:     {core_report.get('scale_min', '?')} .. {core_report.get('scale_max', '?')}")
        log(f"  Offset range:    {core_report.get('offset_min', '?')} .. {core_report.get('offset_max', '?')}")
    log("")
    log("Processing times:")
    for label, seconds in timings.items():
        log(f"  {label:<30} {format_seconds(seconds)}")


def main() -> int:
    total_start = time.perf_counter()
    timer = StepTimer()
    args = parse_args()
    if args.resampler != "mapcoord":
        raise ValueError("--resampler reproject is reserved for future use; use --resampler mapcoord")

    reference = args.reference.expanduser().resolve()
    target = args.target.expanduser().resolve()
    output = args.output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    diag_dir = (args.diag_dir or default_diag_dir(output)).expanduser().resolve()
    diag_dir.mkdir(parents=True, exist_ok=True)

    binary_path = args.binary.expanduser().resolve() if args.binary else LNC_BINARY
    binary = timer.run("Build/check C normalizer", lambda: ensure_binary(binary_path, rebuild=args.rebuild))
    siril_path = find_siril_path(args.siril_path)
    log(f"[LNC-WCS] Siril: {siril_path}")

    temp_context = tempfile.TemporaryDirectory(prefix="lnc-platesolved-")
    temp_dir = Path(temp_context.name)
    wrapper_report_path = diag_dir / "platesolved_pair_report.json"
    siril_reports: dict[str, dict] = {}
    intermediate_outputs: dict[str, str] = {}
    normalized_diagnostic_outputs: dict[str, str] = {}

    try:
        ref_fits, ref_prepare_report = timer.run(
            "Prepare reference input",
            lambda: normalize_input_path(reference, temp_dir, siril_path, args.timeout),
        )
        siril_reports["ref input"] = ref_prepare_report
        target_fits, target_prepare_report = timer.run(
            "Prepare target input",
            lambda: normalize_input_path(target, temp_dir, siril_path, args.timeout),
        )
        siril_reports["target input"] = target_prepare_report

        ref_wcs_path, ref_wcs, ref_wcs_report = timer.run(
            "Validate reference WCS",
            lambda: ensure_wcs_path(
                role="reference",
                source_fits=ref_fits,
                override_fits=args.platesolve_reference,
                temp_dir=temp_dir,
                siril_path=siril_path,
                timeout=args.timeout,
                assume_solved=True,
            ),
        )
        target_wcs_path, target_wcs, target_wcs_report = timer.run(
            "Ensure target WCS",
            lambda: ensure_wcs_path(
                role="target",
                source_fits=target_fits,
                override_fits=args.platesolve_target,
                temp_dir=temp_dir,
                siril_path=siril_path,
                timeout=args.timeout,
                assume_solved=args.assume_solved,
            ),
        )
        if target_wcs_report.get("platesolved"):
            siril_reports["target platesolve"] = target_wcs_report
        reference_data, _ = read_image_and_header(ref_wcs_path)
        target_data, target_header = read_image_and_header(target_wcs_path)
        if read_shape(target_wcs_path) != (target_wcs.width, target_wcs.height):
            raise ValueError("Target WCS dimensions do not match target image dimensions")

        reprojected, reproject_report = timer.run(
            "Reproject reference",
            lambda: reproject_reference_to_target_grid(
                reference_data,
                ref_wcs,
                target_wcs,
                tile_pixels=args.reproject_tile_pixels,
            ),
        )
        if reproject_report["finite_pixels"] <= 0:
            raise ValueError("Reprojected reference has no finite overlap with target")

        raw_reprojected_path = diag_dir / "reference_reprojected_raw.fits"
        write_float_fits(
            raw_reprojected_path,
            reprojected,
            target_header,
            {
                "LNCGEOM": ("platesolve", "Wide reference reprojected to target grid"),
                "LNCCOV": (float(reproject_report["finite_coverage_fraction"]), "Finite coverage fraction"),
            },
        )

        scale_report = timer.run(
            "Pre-scale reprojected reference",
            lambda: robust_reference_scale_factor(reprojected, target_data),
        )
        scale_factor = float(scale_report["factor"])
        scaled_reprojected = (reprojected / scale_factor).astype(np.float32)
        scaled_reprojected_path = diag_dir / "reference_reprojected_scaled.fits"
        write_float_fits(
            scaled_reprojected_path,
            scaled_reprojected,
            target_header,
            {
                "LNCGEOM": ("platesolve", "Wide reference reprojected to target grid"),
                "LNCK": (scale_factor, "Reference pre-scale divisor"),
                "LNCCOV": (float(reproject_report["finite_coverage_fraction"]), "Finite coverage fraction"),
            },
        )

        value_scale_report = timer.run(
            "Infer FITS value scale",
            lambda: choose_pipeline_value_scale(scaled_reprojected_path, target_wcs_path),
        )
        value_scale = str(value_scale_report["scale"])
        log(f"[LNC-WCS] FITS value scale: {value_scale}")

        ref_findstar_path = diag_dir / "reference_reprojected_findstar.fits"
        fill_report = timer.run(
            "Fill NaN reference copy",
            lambda: write_nan_filled_copy(scaled_reprojected_path, ref_findstar_path),
        )
        ref_star_list = diag_dir / "reference_stars.lst"
        target_star_list = diag_dir / "target_stars.lst"
        siril_reports["ref stars"] = timer.run(
            "Detect reference stars",
            lambda: run_findstar(ref_findstar_path, ref_star_list, siril_path, args.timeout),
        )
        siril_reports["target stars"] = timer.run(
            "Detect target stars",
            lambda: run_findstar(target_wcs_path, target_star_list, siril_path, args.timeout),
        )
        ref_stars = timer.run("Parse reference stars", lambda: parse_star_list(ref_star_list))
        target_stars = timer.run("Parse target stars", lambda: parse_star_list(target_star_list))

        saturation_threshold = args.saturation_threshold
        if saturation_threshold is not None and saturation_threshold < 0:
            saturation_threshold = None
        mask_path = diag_dir / "star_mask.fits"
        mask_stats = timer.run(
            "Build star/saturation mask",
            lambda: build_mask(
                ref_path=scaled_reprojected_path,
                target_path=target_wcs_path,
                ref_stars=ref_stars,
                target_stars=target_stars,
                output_path=mask_path,
                radius_min=args.mask_radius_min,
                radius_factor=args.mask_radius_factor,
                radius_max=args.mask_radius_max,
                saturation_threshold=saturation_threshold,
                saturation_dilation=args.saturation_dilation,
            ),
        )
        if args.save_intermediate_fits:
            intermediate_outputs = timer.run(
                "Save intermediate FITS",
                lambda: write_intermediate_masked_fits(
                    reference_fits=scaled_reprojected_path,
                    target_fits=target_wcs_path,
                    mask_path=mask_path,
                    diag_dir=diag_dir,
                    value_scale=value_scale,
                ),
            )

        core_report = diag_dir / "local_normalize_report.json"
        command = [
            str(binary),
            "--background-estimator",
            args.background_estimator,
            "--mask",
            str(mask_path),
            "--diag-dir",
            str(diag_dir),
            *(["--save-backgrounds"] if args.save_intermediate_fits else []),
            "--report",
            str(core_report),
            "--grid-spacing",
            str(args.grid_spacing),
            "--window-size",
            str(args.window_size),
            "--min-samples",
            str(args.min_samples),
            "--trim-fraction",
            str(args.trim_fraction),
            "--scale-min",
            str(args.scale_min),
            "--scale-max",
            str(args.scale_max),
            "--smooth-passes",
            str(args.smooth_passes),
            "--min-valid-fraction",
            str(args.min_valid_fraction),
            *(
                [
                    "--sample-patch-size",
                    str(args.sample_patch_size),
                    "--sample-stride",
                    str(args.sample_stride),
                    "--min-patches",
                    str(args.min_patches),
                    "--sample-min-valid",
                    str(args.sample_min_valid),
                    "--sample-reject-k",
                    str(args.sample_reject_k),
                ]
                if args.background_estimator == "sample-median"
                else []
            ),
            str(scaled_reprojected_path),
            str(target_wcs_path),
            str(output),
        ]
        timer.run("Run C normalization core", lambda: subprocess.run(command, check=True))
        normalized_diagnostic_outputs = timer.run(
            "Normalize diagnostics",
            lambda: normalize_core_diagnostics(
                diag_dir,
                save_backgrounds=args.save_intermediate_fits,
                value_scale=value_scale,
            ),
        )
        timer.run("Apply final output format", lambda: apply_output_format(output, args.output_format, value_scale))

        geometry_report = {
            "reference": {
                "source": str(reference),
                "fits": str(ref_wcs_path),
                "wcs_source": ref_wcs_report,
                "width": ref_wcs.width,
                "height": ref_wcs.height,
                "has_sip": ref_wcs.has_sip,
                "radesys": ref_wcs.radesys,
                "pixel_scale_arcsec": ref_wcs.pixel_scale_arcsec,
            },
            "target": {
                "source": str(target),
                "fits": str(target_wcs_path),
                "wcs_source": target_wcs_report,
                "width": target_wcs.width,
                "height": target_wcs.height,
                "has_sip": target_wcs.has_sip,
                "radesys": target_wcs.radesys,
                "pixel_scale_arcsec": target_wcs.pixel_scale_arcsec,
            },
            "reprojection": reproject_report,
        }
        parameters = {
            "geometry": "platesolve",
            "resampler": args.resampler,
            "reproject_tile_pixels": args.reproject_tile_pixels,
            "background_estimator": args.background_estimator,
            "grid_spacing": args.grid_spacing,
            "window_size": args.window_size,
            "min_samples": args.min_samples,
            "trim_fraction": args.trim_fraction,
            "scale_min": args.scale_min,
            "scale_max": args.scale_max,
            "smooth_passes": args.smooth_passes,
            "min_valid_fraction": args.min_valid_fraction,
            "mask_radius_min": args.mask_radius_min,
            "mask_radius_factor": args.mask_radius_factor,
            "mask_radius_max": args.mask_radius_max,
            "saturation_threshold": saturation_threshold,
            "saturation_dilation": args.saturation_dilation,
            "save_intermediate_fits": args.save_intermediate_fits,
            "output_format": args.output_format,
            "value_scale": value_scale,
            "value_scale_report": value_scale_report,
            "reference_scale_factor": scale_report,
            "sample_patch_size": args.sample_patch_size,
            "sample_stride": args.sample_stride,
            "min_patches": args.min_patches,
            "sample_min_valid": args.sample_min_valid,
            "sample_reject_k": args.sample_reject_k,
        }
        timer.run(
            "Preserve FITS header/provenance",
            lambda: preserve_header_and_add_lnc_metadata(
                output_path=output,
                target_fits=target_wcs_path,
                reference_source=reference,
                target_source=target,
                reference_fits=scaled_reprojected_path,
                parameters=parameters,
                mask_stats=mask_stats,
                core_report=core_report,
            ),
        )
        timer.timings["Total wall time"] = time.perf_counter() - total_start

        wrapper_report = {
            "reference": str(reference),
            "target": str(target),
            "reference_fits": str(ref_wcs_path),
            "target_fits": str(target_wcs_path),
            "reprojected_reference_raw": str(raw_reprojected_path),
            "reprojected_reference_scaled": str(scaled_reprojected_path),
            "reference_findstar_fits": str(ref_findstar_path),
            "output": str(output),
            "diagnostics": str(diag_dir),
            "geometry": geometry_report,
            "value_scale": value_scale_report,
            "reference_scale_factor": scale_report,
            "nan_fill": fill_report,
            "mask": mask_stats,
            "parameters": parameters,
            "core_report": str(core_report),
            "intermediate_outputs": intermediate_outputs,
            "normalized_diagnostic_outputs": normalized_diagnostic_outputs,
            "command": command,
            "timings_seconds": timer.timings,
            "siril_reports": siril_reports,
        }
        write_wrapper_report(wrapper_report_path, wrapper_report)
        timer.run(
            "Stamp plate-solve metadata",
            lambda: write_plate_solved_metadata(
                output_path=output,
                geometry_report=geometry_report,
                scale_report=scale_report,
                wrapper_report_path=wrapper_report_path,
            ),
        )
        print_summary(
            output=output,
            diag_dir=diag_dir,
            timings=timer.timings,
            mask_stats=mask_stats,
            core_report=read_json_if_exists(core_report),
            wrapper_report_path=wrapper_report_path,
            geometry_report=geometry_report,
            scale_report=scale_report,
        )
    finally:
        if args.keep_temp:
            print(f"Temporary files kept at {temp_dir}", file=sys.stderr)
        else:
            temp_context.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
