#!/usr/bin/env python3
"""Plate-solved SSA-LNC without resampling either science image.

Only the sparse target-to-reference WCS/SIP mesh crosses image geometries.  The
companion C program evaluates native background grids and applies its smooth
offset directly to the target pixels.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from astropy.io import fits
from PIL import Image, ImageDraw

from lnc_platesolved_pair import (
    WcsInfo,
    read_celestial_wcs,
    transform_world_frame,
)
from lnc_registered_pair import (
    LNC_DIR,
    StepTimer,
    append_history_chunks,
    compact_json_for_history,
    default_diag_dir,
    find_siril_path,
    normalize_input_path,
    parse_siril_script_report,
    parse_star_list,
    read_json_if_exists,
    remove_data_scaling_cards,
    run_siril,
    siril_quote,
    write_wrapper_report,
)
from lnc_star_scale import StarScaleOptions, estimate_star_scale, run_lnc_findstar
from lnc_unregistered_pair import (
    apply_output_format_for_value_scale,
    build_single_mask,
    choose_pipeline_value_scale,
)


SSA_BINARY = LNC_DIR / "bin" / "lnc_platesolved_ssa_pair"


def _world_to_reference(target_wcs: WcsInfo, reference_wcs: WcsInfo, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Map target array pixel coordinates to reference array coordinates."""
    ra, dec = target_wcs.wcs.all_pix2world(np.asarray(x, dtype=float), np.asarray(y, dtype=float), 0)
    ra, dec = transform_world_frame(
        np.asarray(ra, dtype=float),
        np.asarray(dec, dtype=float),
        source_radesys=target_wcs.radesys,
        target_radesys=reference_wcs.radesys,
    )
    try:
        rx, ry = reference_wcs.wcs.all_world2pix(ra, dec, 0, quiet=True)
    except TypeError:  # old astropy
        rx, ry = reference_wcs.wcs.all_world2pix(ra, dec, 0)
    return np.column_stack([np.asarray(rx, dtype=float), np.asarray(ry, dtype=float)])


def ensure_ssa_wcs(
    *,
    source: Path,
    override: Path | None,
    temp_dir: Path,
    siril_path: str,
    timeout: float,
    assume_solved: bool,
) -> tuple[Path, WcsInfo, dict[str, object]]:
    """Resolve a usable WCS, solving with the required fifth-order SIP command."""
    if override is not None:
        path = override.expanduser().resolve()
        return path, read_celestial_wcs(path), {"source": "override", "platesolved": False}
    try:
        return source, read_celestial_wcs(source), {"source": "header", "platesolved": False}
    except ValueError as original_error:
        if assume_solved:
            raise
        solved = temp_dir / f"{source.stem}_order5_platesolved.fit"
        command = "platesolve -force -noflip -order=5"
        script = f"""requires 1.2.0
load {siril_quote(source)}
{command}
save {siril_quote(solved)}
close
"""
        result = run_siril(siril_path, temp_dir, script, context=f"plate solving {source.name}", timeout=timeout)
        info = read_celestial_wcs(solved)
        report = parse_siril_script_report(f"{result.stdout}\n{result.stderr}")
        report.update({"source": "siril", "platesolved": True, "platesolve_command": command, "original_wcs_error": str(original_error)})
        return solved, info, report


def _mesh_axes(width: int, height: int, spacing: int) -> tuple[np.ndarray, np.ndarray]:
    if spacing < 1:
        raise ValueError("map spacing must be positive")
    return (
        np.minimum(np.arange(math.ceil((width - 1) / spacing) + 1) * spacing, width - 1).astype(float),
        np.minimum(np.arange(math.ceil((height - 1) / spacing) + 1) * spacing, height - 1).astype(float),
    )


def build_mapping_mesh(
    reference_wcs: WcsInfo,
    target_wcs: WcsInfo,
    *,
    initial_spacing: int,
    max_error_pixels: float,
    min_overlap_fraction: float,
    max_refinements: int,
) -> tuple[np.ndarray, np.ndarray, dict[str, object]]:
    """Create and validate the C contract's float32 sparse mapping mesh."""
    spacing = initial_spacing
    last_report: dict[str, object] = {}
    for refinement in range(max_refinements + 1):
        xs, ys = _mesh_axes(target_wcs.width, target_wcs.height, spacing)
        yy, xx = np.meshgrid(ys, xs, indexing="ij")
        mapped = _world_to_reference(target_wcs, reference_wcs, xx.ravel(), yy.ravel())
        mx = mapped[:, 0].reshape(yy.shape)
        my = mapped[:, 1].reshape(yy.shape)
        edge_epsilon = 1e-5
        valid = (
            np.isfinite(mx)
            & np.isfinite(my)
            & (mx >= -edge_epsilon)
            & (mx <= reference_wcs.width - 1 + edge_epsilon)
            & (my >= -edge_epsilon)
            & (my <= reference_wcs.height - 1 + edge_epsilon)
        )
        mx = np.clip(mx, 0.0, reference_wcs.width - 1)
        my = np.clip(my, 0.0, reference_wcs.height - 1)
        mx[~valid] = np.nan
        my[~valid] = np.nan

        errors: list[float] = []
        checked = 0
        for gy in range(len(ys) - 1):
            for gx in range(len(xs) - 1):
                corners_x = mx[gy : gy + 2, gx : gx + 2]
                corners_y = my[gy : gy + 2, gx : gx + 2]
                if not np.isfinite(corners_x).all() or not np.isfinite(corners_y).all():
                    continue
                cx, cy = (xs[gx] + xs[gx + 1]) / 2, (ys[gy] + ys[gy + 1]) / 2
                direct = _world_to_reference(target_wcs, reference_wcs, np.array([cx]), np.array([cy]))[0]
                interpolated = np.array([np.mean(corners_x), np.mean(corners_y)])
                if np.isfinite(direct).all():
                    errors.append(float(np.hypot(*(direct - interpolated))))
                    checked += 1
        coverage = float(valid.mean())
        rms = float(np.sqrt(np.mean(np.square(errors)))) if errors else math.inf
        maximum = float(max(errors)) if errors else math.inf
        last_report = {
            "map_spacing": spacing,
            "grid_width": int(len(xs)),
            "grid_height": int(len(ys)),
            "node_coverage_fraction": coverage,
            "validation_centers": checked,
            "interpolation_rms_reference_pixels": rms,
            "interpolation_max_reference_pixels": maximum,
            "refinement": refinement,
        }
        if coverage < min_overlap_fraction:
            last_report["failed_gate"] = "overlap"
            raise ValueError(
                "WCS/SIP mapping mesh did not satisfy overlap/error gates: "
                f"{json.dumps(last_report, sort_keys=True)}"
            )
        if checked and maximum <= max_error_pixels:
            return mx.astype(np.float32), my.astype(np.float32), last_report
        spacing //= 2
        if spacing < 1:
            break
    raise ValueError(
        "WCS/SIP mapping mesh did not satisfy overlap/error gates: "
        f"{json.dumps(last_report, sort_keys=True)}"
    )


def write_mapping_fits(path: Path, data: np.ndarray, *, spacing: int, target: WcsInfo, kind: str) -> None:
    header = fits.Header()
    header["LNCGEOM"] = ("wcs-sip", "Target-to-reference sparse WCS mapping")
    header["LNCMAPSP"] = (spacing, "Sparse map node spacing in target pixels")
    header["LNCMAPK"] = (kind, "Reference coordinate component")
    header["LNCW"] = (target.width, "Target width represented by sparse map")
    header["LNCH"] = (target.height, "Target height represented by sparse map")
    fits.writeto(path, np.asarray(data, dtype=np.float32), header=header, overwrite=True)


def array_mapper_for_siril(reference_wcs: WcsInfo, target_wcs: WcsInfo):
    def mapper(points: np.ndarray) -> np.ndarray:
        points = np.asarray(points, dtype=float)
        mapped = _world_to_reference(target_wcs, reference_wcs, points[:, 0], target_wcs.height - 1 - points[:, 1])
        mapped[:, 1] = reference_wcs.height - 1 - mapped[:, 1]
        return mapped

    return mapper


def _positive_pixel_size(
    angular_arcmin: float,
    pixel_scale_arcsec: float,
    *,
    name: str,
) -> int:
    """Convert a positive angular scale to a usable native-pixel size."""
    if not math.isfinite(angular_arcmin) or angular_arcmin <= 0.0:
        raise ValueError(f"{name} must be a positive finite number of arcminutes")
    if not math.isfinite(pixel_scale_arcsec) or pixel_scale_arcsec <= 0.0:
        raise ValueError(f"Cannot resolve {name}: WCS pixel scale is invalid")
    return max(1, int(round(angular_arcmin * 60.0 / pixel_scale_arcsec)))


def resolve_background_scales(
    args: argparse.Namespace,
    reference_wcs: WcsInfo,
    target_wcs: WcsInfo,
) -> dict[str, object]:
    """Resolve common angular defaults and explicit per-image pixel overrides.

    Pixel options deliberately override their matching angular setting so legacy
    tuning remains possible while the default cross-train behavior is angularly
    equivalent.
    """
    requested = {
        "grid_arcmin": float(args.background_grid_arcmin),
        "window_arcmin": float(args.background_window_arcmin),
    }
    resolved = {
        "reference_grid_spacing": (
            int(args.reference_grid_spacing)
            if args.reference_grid_spacing is not None
            else _positive_pixel_size(requested["grid_arcmin"], reference_wcs.pixel_scale_arcsec, name="--background-grid-arcmin")
        ),
        "reference_window_size": (
            int(args.reference_window_size)
            if args.reference_window_size is not None
            else _positive_pixel_size(requested["window_arcmin"], reference_wcs.pixel_scale_arcsec, name="--background-window-arcmin")
        ),
        "target_grid_spacing": (
            int(args.target_grid_spacing)
            if args.target_grid_spacing is not None
            else _positive_pixel_size(requested["grid_arcmin"], target_wcs.pixel_scale_arcsec, name="--background-grid-arcmin")
        ),
        "target_window_size": (
            int(args.target_window_size)
            if args.target_window_size is not None
            else _positive_pixel_size(requested["window_arcmin"], target_wcs.pixel_scale_arcsec, name="--background-window-arcmin")
        ),
    }
    if any(value <= 0 for value in resolved.values()):
        raise ValueError("Explicit native background grid/window values must be positive")
    return {
        "requested_angular_arcmin": requested,
        "pixel_overrides": {
            "reference_grid_spacing": args.reference_grid_spacing,
            "reference_window_size": args.reference_window_size,
            "target_grid_spacing": args.target_grid_spacing,
            "target_window_size": args.target_window_size,
        },
        "resolved_native_pixels": resolved,
        "pixel_scales_arcsec_per_pixel": {
            "reference": reference_wcs.pixel_scale_arcsec,
            "target": target_wcs.pixel_scale_arcsec,
        },
    }


def write_star_products(
    report: dict[str, object], diag_dir: Path, *, plot_percentile: float = 90.0
) -> None:
    if not 0.0 < plot_percentile <= 100.0:
        raise ValueError("--flux-plot-percentile must be in (0, 100]")
    rows = list(report.get("matches", []))
    csv_path = diag_dir / "matched_star_fluxes.csv"
    fields = sorted({key for row in rows if isinstance(row, dict) for key in row})
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    used = [r for r in rows if r.get("used_for_scale")]
    rejected = [r for r in rows if not r.get("used_for_scale")]
    measured = [
        r
        for r in rows
        if r.get("flux_a") is not None and r.get("flux_b") is not None
    ]
    if measured:
        x_max = float(np.percentile([float(r["flux_a"]) for r in measured], plot_percentile))
        y_max = float(np.percentile([float(r["flux_b"]) for r in measured], plot_percentile))
    else:
        x_max = y_max = math.nan

    def visible(values: list[dict[str, object]]) -> list[dict[str, object]]:
        if not math.isfinite(x_max) or not math.isfinite(y_max):
            return []
        return [
            r
            for r in values
            if r.get("flux_a") is not None
            and r.get("flux_b") is not None
            and float(r["flux_a"]) <= x_max
            and float(r["flux_b"]) <= y_max
        ]

    visible_used = visible(used)
    visible_rejected = visible(rejected)
    fig, (ax, residual_ax) = plt.subplots(2, 1, figsize=(8, 8), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    for values, color, label in ((visible_rejected, "#999999", "rejected"), (visible_used, "#1f77b4", "used")):
        x = [r["flux_a"] for r in values if r.get("flux_a") is not None and r.get("flux_b") is not None]
        y = [r["flux_b"] for r in values if r.get("flux_a") is not None and r.get("flux_b") is not None]
        if x:
            ax.scatter(x, y, s=12, alpha=0.7, c=color, label=label)
    ratio = report.get("scale_b_over_a")
    if ratio is not None and visible_used:
        x = np.asarray([r["flux_a"] for r in visible_used], dtype=float)
        y = np.asarray([r["flux_b"] for r in visible_used], dtype=float)
        ax.plot([x.min(), x.max()], [float(ratio) * x.min(), float(ratio) * x.max()], "r-", label="robust ratio")
        residual_ax.scatter(x, y - float(ratio) * x, s=12, c="#1f77b4")
        residual_ax.axhline(0, color="black", linewidth=0.7)
    if math.isfinite(x_max) and math.isfinite(y_max):
        ax.set_xlim(left=0.0, right=max(x_max, np.finfo(float).eps))
        ax.set_ylim(bottom=0.0, top=max(y_max, np.finfo(float).eps))
    ax.set_title(f"Matched star fluxes: lower {plot_percentile:g}% range")
    ax.set_ylabel("Target aperture flux")
    ax.legend(loc="best")
    ax.grid(alpha=0.25)
    residual_ax.set_xlabel("Reference aperture flux")
    residual_ax.set_ylabel("Residual")
    residual_ax.grid(alpha=0.25)
    fig.tight_layout()
    fig.savefig(diag_dir / "flux_scatter.png", dpi=150)
    plt.close(fig)
    report["flux_plot"] = {
        "percentile": plot_percentile,
        "reference_flux_max": x_max,
        "target_flux_max": y_max,
        "displayed_used": len(visible_used),
        "displayed_rejected": len(visible_rejected),
        "fit_uses_all_retained_stars": True,
    }


def map_reference_stars_to_target(
    reference_stars: list[object],
    reference_wcs: WcsInfo,
    target_wcs: WcsInfo,
) -> np.ndarray:
    """Map Siril reference-star coordinates to target raster coordinates."""
    if not reference_stars:
        return np.empty((0, 2), dtype=float)
    x = np.asarray([float(getattr(star, "x")) for star in reference_stars])
    y = reference_wcs.height - 1 - np.asarray(
        [float(getattr(star, "y")) for star in reference_stars]
    )
    ra, dec = reference_wcs.wcs.all_pix2world(x, y, 0)
    ra, dec = transform_world_frame(
        np.asarray(ra, dtype=float),
        np.asarray(dec, dtype=float),
        source_radesys=reference_wcs.radesys,
        target_radesys=target_wcs.radesys,
    )
    try:
        tx, ty = target_wcs.wcs.all_world2pix(ra, dec, 0, quiet=True)
    except TypeError:  # old astropy
        tx, ty = target_wcs.wcs.all_world2pix(ra, dec, 0)
    return np.column_stack(
        [np.asarray(tx, dtype=float), np.asarray(ty, dtype=float)]
    )


def render_reference_stars_on_target(
    target_path: Path,
    reference_stars: list[object],
    star_scale_report: dict[str, object],
    reference_wcs: WcsInfo,
    target_wcs: WcsInfo,
    diag_dir: Path,
    *,
    siril_path: str,
    timeout: float,
) -> dict[str, object]:
    """Show mapped reference and corresponding target stars on the target."""
    base_path = diag_dir / "_target_autostretched.jpg"
    output_path = diag_dir / "reference_stars_on_target.jpg"
    commands = [
        f"load {siril_quote(target_path)}",
        "autostretch -linked",
        f"savejpg {siril_quote(base_path.with_suffix(''))} 100",
        "close",
    ]
    script = "requires 1.5.0\n" + "\n".join(commands) + "\n"
    base_path.unlink(missing_ok=True)
    output_path.unlink(missing_ok=True)
    try:
        result = run_siril(
            siril_path,
            diag_dir,
            script,
            context=f"rendering target star overlay {target_path.name}",
            timeout=timeout,
        )
        mapped = map_reference_stars_to_target(
            reference_stars, reference_wcs, target_wcs
        )
        with Image.open(base_path) as source:
            image = source.convert("RGB")
        if image.size != (target_wcs.width, target_wcs.height):
            raise ValueError(
                "Siril target JPEG dimensions do not match target geometry: "
                f"{image.size} vs {(target_wcs.width, target_wcs.height)}"
            )
        draw = ImageDraw.Draw(image)
        # Keep markers legible after full-resolution images are reduced for
        # reports and montages.
        radius = max(6, int(round(min(image.size) / 300)))
        width = max(2, radius // 3)
        pairs: list[tuple[float, float, float, float]] = []
        for row in star_scale_report.get("matches", []):
            if not isinstance(row, dict):
                continue
            reference_index = int(row["reference_index"])
            if not 0 <= reference_index < len(mapped):
                continue
            reference_x = float(mapped[reference_index, 0])
            # Siril writes its JPEG in the opposite vertical orientation to the
            # FITS array returned by WCS.  JPEG y therefore equals Siril y.
            reference_y = target_wcs.height - 1 - float(mapped[reference_index, 1])
            target_x = float(row["target_x_siril"])
            target_y = float(row["target_y_siril"])
            coordinates = (reference_x, reference_y, target_x, target_y)
            if not all(math.isfinite(value) for value in coordinates):
                continue
            if not all(
                0 <= x < target_wcs.width and 0 <= y < target_wcs.height
                for x, y in (
                    (reference_x, reference_y),
                    (target_x, target_y),
                )
            ):
                continue
            pairs.append(coordinates)

        # Draw connectors first so both endpoint markers remain legible.
        for reference_x, reference_y, target_x, target_y in pairs:
            draw.line(
                (reference_x, reference_y, target_x, target_y),
                fill=(255, 255, 0),
                width=1,
            )
        for reference_x, reference_y, target_x, target_y in pairs:
            draw.line(
                (
                    reference_x - radius,
                    reference_y,
                    reference_x + radius,
                    reference_y,
                ),
                fill=(255, 0, 0),
                width=width,
            )
            draw.line(
                (
                    reference_x,
                    reference_y - radius,
                    reference_x,
                    reference_y + radius,
                ),
                fill=(255, 0, 0),
                width=width,
            )
            draw.line(
                (
                    target_x - radius,
                    target_y - radius,
                    target_x + radius,
                    target_y + radius,
                ),
                fill=(0, 128, 255),
                width=width,
            )
            draw.line(
                (
                    target_x - radius,
                    target_y + radius,
                    target_x + radius,
                    target_y - radius,
                ),
                fill=(0, 128, 255),
                width=width,
            )
        image.save(output_path, quality=100)
        return {
            "status": "succeeded",
            "path": str(output_path),
            "reference_stars": len(reference_stars),
            "matched_pairs_drawn": len(pairs),
            "markers": {
                "mapped_reference": {
                    "shape": "plus",
                    "color": "red",
                    "radius_pixels": radius,
                },
                "target": {
                    "shape": "x",
                    "color": "blue",
                    "radius_pixels": radius,
                },
                "connector": {"color": "yellow", "width_pixels": 1},
            },
            "commands": commands,
            "siril_report": parse_siril_script_report(
                f"{result.stdout}\n{result.stderr}"
            ),
        }
    finally:
        base_path.unlink(missing_ok=True)


def _bounded_fits_sample(path: Path, *, max_pixels: int) -> tuple[np.ndarray, int]:
    """Return a strided float32 sample without materialising a full FITS image."""
    with fits.open(path, memmap=True) as hdul:
        data = hdul[0].data
        if data is None or data.ndim != 2:
            raise ValueError(f"{path} is not a 2D FITS image")
        stride = max(1, math.ceil(math.sqrt(data.size / max_pixels)))
        return np.array(data[::stride, ::stride], dtype=np.float32, copy=True), stride


def _sample_residual(left: Path, right: Path, *, max_pixels: int) -> tuple[np.ndarray, float, int]:
    """Return a bounded paired residual sample and sampled overlap fraction."""
    with fits.open(left, memmap=True) as left_hdul, fits.open(right, memmap=True) as right_hdul:
        left_data, right_data = left_hdul[0].data, right_hdul[0].data
        if left_data is None or right_data is None or left_data.shape != right_data.shape:
            raise ValueError(f"Diagnostic geometry mismatch: {left} vs {right}")
        stride = max(1, math.ceil(math.sqrt(left_data.size / max_pixels)))
        residual = (
            np.asarray(left_data[::stride, ::stride], dtype=np.float32)
            - np.asarray(right_data[::stride, ::stride], dtype=np.float32)
        )
    finite = np.isfinite(residual)
    return residual[finite], float(finite.mean()), stride


def _residual_metrics(prefix: str, values: np.ndarray) -> dict[str, float]:
    if not values.size:
        return {}
    median = float(np.median(values))
    return {
        f"{prefix}_median": median,
        f"{prefix}_mad": float(np.median(np.abs(values - median))),
        f"{prefix}_rms": float(np.sqrt(np.mean(np.square(values, dtype=np.float64)))),
    }


BACKGROUND_DIAGNOSTIC_NAMES = (
    "reference_background_native",
    "target_background_native",
    "reference_background_mapped",
    "scaled_target_background",
    "offset_map",
    "corrected_target_background_native",
)

# Only these three background fields are rendered for visual review.  The other
# FITS fields remain available for quantitative validation without adding
# redundant JPEGs.
BACKGROUND_VISUAL_NAMES = {
    "reference_background_mapped": "reference_background_in_target_geometry",
    "scaled_target_background": "target_background_scaled",
    "offset_map": "offset_map",
}


def render_background_jpegs(
    diag_dir: Path, *, siril_path: str, timeout: float
) -> dict[str, object]:
    """Render each available FITS diagnostic through Siril's documented AutoSTF."""
    started = time.perf_counter()
    rendered: dict[str, dict[str, object]] = {}
    for source_name, output_name in BACKGROUND_VISUAL_NAMES.items():
        fits_path = diag_dir / f"{source_name}.fits"
        if not fits_path.exists():
            continue
        jpg_path = diag_dir / f"{output_name}.jpg"
        commands = [
            f"load {siril_quote(fits_path)}",
            "autostretch -linked",
            f"savejpg {siril_quote(jpg_path.with_suffix(''))} 100",
            "close",
        ]
        script = "requires 1.5.0\n" + "\n".join(commands) + "\n"
        started_file = time.perf_counter()
        entry: dict[str, object] = {
            "fits_path": str(fits_path),
            "jpg_path": str(jpg_path),
            "commands": commands,
            "script": script,
        }
        try:
            jpg_path.unlink(missing_ok=True)
            result = run_siril(
                siril_path,
                diag_dir,
                script,
                context=f"rendering background diagnostic {fits_path.name}",
                timeout=timeout,
            )
            if not jpg_path.is_file() or jpg_path.stat().st_size == 0:
                raise RuntimeError("Siril exited successfully but did not create a non-empty JPEG")
            entry["status"] = "succeeded"
            entry["siril_report"] = parse_siril_script_report(f"{result.stdout}\n{result.stderr}")
        except Exception as exc:
            jpg_path.unlink(missing_ok=True)
            entry["status"] = "failed"
            entry["error"] = f"{type(exc).__name__}: {exc}"
        entry["duration_seconds"] = time.perf_counter() - started_file
        rendered[output_name] = entry

    return {
        "command_documentation": {
            "autostretch": "autostretch -linked",
            "savejpg": "savejpg filename [quality]",
            "jpg_quality": 100,
        },
        "files": rendered,
        "total_seconds": time.perf_counter() - started,
    }


def write_background_products(
    diag_dir: Path,
    *,
    siril_path: str,
    timeout: float,
    metric_sample_pixels: int = 1_000_000,
) -> dict[str, object]:
    """Write the three essential background images and independent metrics.

    Full-resolution FITS fields remain the diagnostic record. Metrics use
    deterministic strided samples, while visualizations come solely from
    Siril's AutoSTF JPEG output.
    """
    paths = {
        name: diag_dir / f"{name}.fits"
        for name in BACKGROUND_DIAGNOSTIC_NAMES
        if (diag_dir / f"{name}.fits").exists()
    }
    siril_jpegs = render_background_jpegs(diag_dir, siril_path=siril_path, timeout=timeout)
    if len(paths) < 3:
        metrics = {"available": sorted(paths), "siril_jpegs": siril_jpegs}
        (diag_dir / "background_metrics.json").write_text(
            json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return metrics
    comparison_names = (
        "reference_background_native",
        "target_background_native",
        "reference_background_mapped",
        "scaled_target_background",
        "corrected_target_background_native",
    )
    # Retain the pre-existing bounded metric sampling accounting. It is not
    # used to stretch an image: all raster diagnostics are Siril JPEGs.
    percentile_count = 0
    per_field_limit = max(1, metric_sample_pixels // len(comparison_names))
    for name in comparison_names:
        if name not in paths:
            continue
        sample, _ = _bounded_fits_sample(paths[name], max_pixels=per_field_limit)
        available = int(np.isfinite(sample).sum())
        percentile_count += min(available, metric_sample_pixels - percentile_count)
        if percentile_count == metric_sample_pixels:
            break

    metrics: dict[str, object] = {
        "available": sorted(paths),
        "siril_jpegs": siril_jpegs,
        "sampling": {
            "metric_sample_pixels_per_comparison": metric_sample_pixels,
            "percentile_total_sample_pixels": percentile_count,
        },
    }
    mapped, scaled = paths.get("reference_background_mapped"), paths.get("scaled_target_background")
    offset, corrected_background = paths.get("offset_map"), paths.get("corrected_target_background_native")
    if mapped is not None and scaled is not None:
        residual, overlap, stride = _sample_residual(mapped, scaled, max_pixels=metric_sample_pixels)
        metrics["overlap_fraction_sampled"] = overlap
        metrics["metric_stride"] = stride
        metrics.update(_residual_metrics("pre_correction", residual))
        if offset is not None:
            # This is an implementation invariant, retained only to detect I/O or
            # arithmetic corruption.  It is not an empirical correction quality metric.
            with fits.open(mapped, memmap=True) as mapped_hdul, fits.open(scaled, memmap=True) as scaled_hdul, fits.open(offset, memmap=True) as offset_hdul:
                shape = mapped_hdul[0].data.shape
                closure_stride = max(1, math.ceil(math.sqrt(np.prod(shape) / metric_sample_pixels)))
                closure = (
                    np.asarray(mapped_hdul[0].data[::closure_stride, ::closure_stride], dtype=np.float32)
                    - (np.asarray(scaled_hdul[0].data[::closure_stride, ::closure_stride], dtype=np.float32)
                       + np.asarray(offset_hdul[0].data[::closure_stride, ::closure_stride], dtype=np.float32))
                )
            metrics.update(_residual_metrics("offset_construction_closure", closure[np.isfinite(closure)]))
        if corrected_background is not None:
            independent, independent_overlap, independent_stride = _sample_residual(
                mapped, corrected_background, max_pixels=metric_sample_pixels
            )
            metrics["independent_validation_overlap_fraction_sampled"] = independent_overlap
            metrics["independent_validation_stride"] = independent_stride
            metrics.update(_residual_metrics("independent_corrected_background", independent))

    if offset is not None:
        offset_sample, _ = _bounded_fits_sample(
            offset, max_pixels=metric_sample_pixels
        )
        metrics["offset_median_sampled"] = float(np.nanmedian(offset_sample))
    (diag_dir / "background_metrics.json").write_text(json.dumps(metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return metrics


def preserve_target_header(output: Path, target_fits: Path, target_source: Path, reference: Path, args: argparse.Namespace, geometry: dict[str, object], scale: float, background_scales: dict[str, object]) -> None:
    with fits.open(output, mode="update", memmap=False) as out_hdul, fits.open(target_fits, memmap=False) as target_hdul:
        output_header = out_hdul[0].header.copy()
        header = target_hdul[0].header.copy()
        for key in ("SIMPLE", "BITPIX", "NAXIS", "NAXIS1", "NAXIS2", "EXTEND"):
            if key in output_header:
                header[key] = output_header[key]
        # Retain C-core format/value-scale provenance while restoring the target
        # science and WCS/SIP metadata from the plate-solved target FITS (which
        # carries both the original science cards and the astrometric solution).
        # target_source is used only for the LNCTARG provenance filename.
        for card in output_header.cards:
            if card.keyword.startswith("LNC"):
                header[card.keyword] = (card.value, card.comment)
        remove_data_scaling_cards(header)
        header["LNCPHOT"] = ("star-scale-additive", "LNC photometric model")
        header["LNCGEOM"] = ("wcs-sip", "LNC WCS/SIP geometry")
        header["LNCGSCL"] = (scale, "Target-to-reference stellar scale")
        header["LNCMAPSP"] = (args.map_spacing, "Sparse map spacing")
        header["LNCCOV"] = (float(geometry["node_coverage_fraction"]), "WCS mesh node coverage")
        angular = background_scales["requested_angular_arcmin"]
        native = background_scales["resolved_native_pixels"]
        header["LNCBGGRD"] = (float(angular["grid_arcmin"]), "Requested background grid arcmin")
        header["LNCBGWIN"] = (float(angular["window_arcmin"]), "Requested background window arcmin")
        header["LNCRGSP"] = (int(native["reference_grid_spacing"]), "Reference background grid pixels")
        header["LNCRWIN"] = (int(native["reference_window_size"]), "Reference background window pixels")
        header["LNCTGSP"] = (int(native["target_grid_spacing"]), "Target background grid pixels")
        header["LNCTWIN"] = (int(native["target_window_size"]), "Target background window pixels")
        header["LNCREF"] = (reference.name[:68], "Reference source filename")
        header["LNCTARG"] = (target_source.name[:68], "Target source filename")
        header.add_history("Plate-solved SSA-LNC: native target pixels, WCS/SIP mapped background only")
        append_history_chunks(header, "LNC SSA map", compact_json_for_history(geometry))
        out_hdul[0].header = header
        out_hdul.flush()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run native-background WCS/SIP SSA-LNC on one pair.")
    parser.add_argument("reference", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--diag-dir", type=Path)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--siril-path", type=Path)
    parser.add_argument("--platesolve-reference", type=Path)
    parser.add_argument("--platesolve-target", type=Path)
    parser.add_argument("--assume-solved", action="store_true")
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--map-spacing", type=int, default=64)
    parser.add_argument("--map-max-error", type=float, default=0.25)
    parser.add_argument("--map-min-overlap", type=float, default=0.30)
    parser.add_argument("--map-max-refinements", type=int, default=4)
    parser.add_argument("--background-grid-arcmin", type=float, default=10.0, help="Common native-background grid scale (default: 10 arcmin)")
    parser.add_argument("--background-window-arcmin", type=float, default=20.0, help="Common native-background window diameter (default: 20 arcmin)")
    parser.add_argument("--reference-grid-spacing", type=int, help="Explicit reference grid pixels; overrides --background-grid-arcmin")
    parser.add_argument("--reference-window-size", type=int, help="Explicit reference window pixels; overrides --background-window-arcmin")
    parser.add_argument("--target-grid-spacing", type=int, help="Explicit target grid pixels; overrides --background-grid-arcmin")
    parser.add_argument("--target-window-size", type=int, help="Explicit target window pixels; overrides --background-window-arcmin")
    parser.add_argument("--min-samples", type=int, default=2000)
    parser.add_argument("--trim-fraction", type=float, default=0.10)
    parser.add_argument("--smooth-passes", type=int, default=2)
    parser.add_argument("--min-valid-fraction", type=float, default=0.30)
    parser.add_argument("--min-mapped-fraction", type=float, default=0.30)
    parser.add_argument("--threads", type=int)
    parser.add_argument("--output-format", choices=("float32", "uint16"), default="float32")
    parser.add_argument("--mask-radius-min", type=float, default=8)
    parser.add_argument("--mask-radius-factor", type=float, default=5)
    parser.add_argument("--mask-radius-max", type=float, default=50)
    parser.add_argument("--saturation-threshold", type=float, default=65535)
    parser.add_argument("--saturation-dilation", type=int, default=2)
    parser.add_argument("--star-scale-match-radius", type=float, default=2)
    parser.add_argument("--star-scale-min-stars", type=int, default=20)
    parser.add_argument("--star-scale-min-r2", type=float, default=0.90)
    parser.add_argument(
        "--flux-plot-percentile",
        type=float,
        default=90.0,
        help="Upper percentile shown on each flux-scatter axis (default: 90)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    started = time.perf_counter()
    timer = StepTimer()
    reference, target, output = (path.expanduser().resolve() for path in (args.reference, args.target, args.output))
    output.parent.mkdir(parents=True, exist_ok=True)
    diag_dir = (args.diag_dir or default_diag_dir(output)).expanduser().resolve()
    diag_dir.mkdir(parents=True, exist_ok=True)
    siril = find_siril_path(args.siril_path)
    binary = (args.binary or SSA_BINARY).expanduser().resolve()
    if args.rebuild:
        subprocess.run(["make", "-C", str(LNC_DIR), str(binary.relative_to(LNC_DIR))], check=True)
    if not binary.exists():
        raise FileNotFoundError(f"SSA-LNC binary is not available: {binary}; build it or pass --binary")
    temp = tempfile.TemporaryDirectory(prefix="lnc-platesolved-ssa-")
    try:
        ref_fits, _ = timer.run(
            "Normalize reference input",
            lambda: normalize_input_path(reference, Path(temp.name), siril, args.timeout),
        )
        target_fits, _ = timer.run(
            "Normalize target input",
            lambda: normalize_input_path(target, Path(temp.name), siril, args.timeout),
        )
        ref_path, ref_wcs, ref_source = timer.run(
            "Resolve reference WCS",
            lambda: ensure_ssa_wcs(source=ref_fits, override=args.platesolve_reference, temp_dir=Path(temp.name), siril_path=siril, timeout=args.timeout, assume_solved=args.assume_solved),
        )
        target_path, target_wcs, target_source = timer.run(
            "Resolve target WCS",
            lambda: ensure_ssa_wcs(source=target_fits, override=args.platesolve_target, temp_dir=Path(temp.name), siril_path=siril, timeout=args.timeout, assume_solved=args.assume_solved),
        )
        background_scales = timer.run(
            "Resolve native background scales",
            lambda: resolve_background_scales(args, ref_wcs, target_wcs),
        )
        resolved_background = background_scales["resolved_native_pixels"]
        map_x, map_y, map_report = timer.run("Build validated WCS/SIP mesh", lambda: build_mapping_mesh(ref_wcs, target_wcs, initial_spacing=args.map_spacing, max_error_pixels=args.map_max_error, min_overlap_fraction=args.map_min_overlap, max_refinements=args.map_max_refinements))
        args.map_spacing = int(map_report["map_spacing"])
        map_x_path, map_y_path = diag_dir / "map_x.fits", diag_dir / "map_y.fits"
        timer.run(
            "Write WCS/SIP mapping mesh",
            lambda: (
                write_mapping_fits(map_x_path, map_x, spacing=args.map_spacing, target=target_wcs, kind="reference_x"),
                write_mapping_fits(map_y_path, map_y, spacing=args.map_spacing, target=target_wcs, kind="reference_y"),
            ),
        )
        wcs_report = {"reference": {"path": str(ref_path), "has_sip": ref_wcs.has_sip, "pixel_scale_arcsec": ref_wcs.pixel_scale_arcsec, "radesys": ref_wcs.radesys}, "target": {"path": str(target_path), "has_sip": target_wcs.has_sip, "pixel_scale_arcsec": target_wcs.pixel_scale_arcsec, "radesys": target_wcs.radesys}, "background_scales": background_scales, "mapping": map_report, "plate_solve": {"reference": ref_source, "target": target_source}}
        (diag_dir / "wcs_mapping_report.json").write_text(json.dumps(wcs_report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        value_scale = str(timer.run("Resolve pipeline value scale", lambda: choose_pipeline_value_scale(ref_path, target_path))["scale"])
        ref_list, target_list = diag_dir / "reference_stars.lst", diag_dir / "target_stars.lst"
        timer.run("Detect reference stars", lambda: run_lnc_findstar(ref_path, ref_list, siril, args.timeout, mode="siril-default"))
        timer.run("Detect target stars", lambda: run_lnc_findstar(target_path, target_list, siril, args.timeout, mode="siril-default"))
        ref_stars, target_stars = timer.run("Parse star catalogs", lambda: (parse_star_list(ref_list), parse_star_list(target_list)))
        saturation = None if args.saturation_threshold < 0 else args.saturation_threshold
        scale_report = timer.run(
            "Measure mapped stellar scale",
            lambda: estimate_star_scale(reference_fits=ref_path, target_fits=target_path, reference_stars=ref_stars, target_stars=target_stars, target_to_reference_mapper=array_mapper_for_siril(ref_wcs, target_wcs), options=StarScaleOptions(match_radius=args.star_scale_match_radius, min_fit_stars=args.star_scale_min_stars, min_r_squared=args.star_scale_min_r2, saturation_threshold=saturation)),
        )
        timer.run(
            "Write stellar diagnostics",
            lambda: write_star_products(
                scale_report, diag_dir, plot_percentile=args.flux_plot_percentile
            ),
        )
        star_overlay = timer.run(
            "Render mapped reference stars on target",
            lambda: render_reference_stars_on_target(
                target_path,
                ref_stars,
                scale_report,
                ref_wcs,
                target_wcs,
                diag_dir,
                siril_path=siril,
                timeout=args.timeout,
            ),
        )
        (diag_dir / "star_scale_report.json").write_text(json.dumps(scale_report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if not scale_report["ok"]:
            raise RuntimeError(f"SSA-LNC star scale failed: {scale_report['message']}")
        global_scale = float(scale_report["target_to_reference_scale"])
        ref_mask = diag_dir / "reference_mask.fit"
        target_mask = diag_dir / "target_mask.fit"
        ref_mask_stats = timer.run(
            "Build reference exclusion mask",
            lambda: build_single_mask(image_path=ref_path, stars=ref_stars, output_path=ref_mask, radius_min=args.mask_radius_min, radius_factor=args.mask_radius_factor, radius_max=args.mask_radius_max, saturation_threshold=saturation, saturation_dilation=args.saturation_dilation),
        )
        target_mask_stats = timer.run(
            "Build target exclusion mask",
            lambda: build_single_mask(image_path=target_path, stars=target_stars, output_path=target_mask, radius_min=args.mask_radius_min, radius_factor=args.mask_radius_factor, radius_max=args.mask_radius_max, saturation_threshold=saturation, saturation_dilation=args.saturation_dilation),
        )
        core_report_path = diag_dir / "platesolved_ssa_core_report.json"
        command = [str(binary), str(ref_path), str(target_path), str(ref_mask), str(target_mask), str(map_x_path), str(map_y_path), str(output), "--global-scale", f"{global_scale:.17g}", "--reference-grid-spacing", str(resolved_background["reference_grid_spacing"]), "--reference-window-size", str(resolved_background["reference_window_size"]), "--target-grid-spacing", str(resolved_background["target_grid_spacing"]), "--target-window-size", str(resolved_background["target_window_size"]), "--min-samples", str(args.min_samples), "--trim-fraction", str(args.trim_fraction), "--smooth-passes", str(args.smooth_passes), "--min-valid-fraction", str(args.min_valid_fraction), "--min-mapped-fraction", str(args.min_mapped_fraction), "--map-spacing", str(args.map_spacing), "--diag-dir", str(diag_dir), "--report", str(core_report_path)]
        if args.threads:
            command.extend(["--threads", str(args.threads)])
        timer.run("Run native SSA-LNC core", lambda: subprocess.run(command, check=True))
        timer.run("Encode corrected output", lambda: apply_output_format_for_value_scale(output, args.output_format, value_scale))
        background_metrics = timer.run(
            "Render Siril background diagnostics",
            lambda: write_background_products(diag_dir, siril_path=siril, timeout=args.timeout),
        )
        timer.run("Preserve target science header", lambda: preserve_target_header(output, target_path, target, reference, args, map_report, global_scale, background_scales))
        wrapper = {
            "reference": str(reference),
            "target": str(target),
            "output": str(output),
            "diagnostics": str(diag_dir),
            "wcs_mapping": wcs_report,
            "star_scale": scale_report,
            "reference_star_overlay": star_overlay,
            "masks": {"reference": ref_mask_stats, "target": target_mask_stats},
            "command": command,
            "core_report": read_json_if_exists(core_report_path),
            "background_metrics": background_metrics,
            "background_jpeg_rendering": background_metrics.get("siril_jpegs", {}),
            "timings_seconds": {**timer.timings, "total": time.perf_counter() - started},
        }
        write_wrapper_report(diag_dir / "platesolved_ssa_report.json", wrapper)
        return 0
    finally:
        temp.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
