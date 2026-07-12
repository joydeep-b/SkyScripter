#!/usr/bin/env python3
"""Compare matched non-saturated star fluxes between two subs.

This is an exploratory QA tool for estimating the relative photometric scale
between two images from the same rig/filter. It intentionally stays outside the
production LNC path while reusing existing Siril registration helpers from
processing/lnc/scripts.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from astropy.io import fits


REPO_ROOT = Path(__file__).resolve().parents[1]
LNC_SCRIPTS_DIR = REPO_ROOT / "processing" / "lnc" / "scripts"
if str(LNC_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(LNC_SCRIPTS_DIR))

from lnc_registered_pair import (  # type: ignore[reportMissingImports] # noqa: E402
    StepTimer,
    find_siril_path,
    format_seconds,
    log,
    normalize_input_path,
    parse_siril_findstar_report,
    parse_star_list,
    read_shape,
    run_siril,
    siril_quote,
)
from lnc_unregistered_pair import (  # type: ignore[reportMissingImports] # noqa: E402
    REGISTRATION_TRANSFORMS,
    apply_homography,
    matrix_to_list,
    registration_transform_candidates,
    run_two_pass_registration,
    siril_to_array_homography,
    validate_target_to_reference_matrix,
)


CSV_FIELDS = (
    "match_id",
    "used_for_fit",
    "flags",
    "x_a",
    "y_a",
    "x_b",
    "y_b",
    "x_b_registered",
    "y_b_registered",
    "match_distance_px",
    "fwhm_a",
    "fwhm_b",
    "aperture_radius_a",
    "annulus_inner_a",
    "annulus_outer_a",
    "aperture_radius_b",
    "annulus_inner_b",
    "annulus_outer_b",
    "flux_a",
    "flux_b",
    "ratio_b_over_a",
    "background_a",
    "background_b",
    "peak_a",
    "peak_b",
    "snr_a",
    "snr_b",
    "aperture_pixels_a",
    "aperture_pixels_b",
    "annulus_pixels_a",
    "annulus_pixels_b",
)

FINDSTAR_MODES = ("siril-default", "lnc-tuned")
LNC_TUNED_FINDSTAR_COMMAND = "setfindstar -radius=3 -sigma=0.5 -roundness=0.8 -moffat -minbeta=1.5 -relax=on"


@dataclass(frozen=True)
class StarMatch:
    reference_index: int
    target_index: int
    x_a: float
    y_a: float
    x_b: float
    y_b: float
    x_b_registered: float
    y_b_registered: float
    distance_px: float
    fwhm_a: float | None
    fwhm_b: float | None


@dataclass(frozen=True)
class ApertureRadii:
    aperture: float
    annulus_inner: float
    annulus_outer: float


@dataclass(frozen=True)
class PhotometryResult:
    flux: float | None
    background: float | None
    peak: float | None
    snr: float | None
    aperture_pixels: int
    annulus_pixels: int
    radii: ApertureRadii
    flags: tuple[str, ...]


@dataclass
class FluxRow:
    match_id: int
    match: StarMatch
    phot_a: PhotometryResult
    phot_b: PhotometryResult
    flags: list[str]
    used_for_fit: bool = False

    @property
    def ratio(self) -> float | None:
        if self.phot_a.flux is None or self.phot_b.flux is None or self.phot_a.flux <= 0.0:
            return None
        return self.phot_b.flux / self.phot_a.flux


@dataclass(frozen=True)
class RobustScaleFit:
    ok: bool
    scale: float | None
    ratio_mad: float | None
    log_ratio_sigma: float | None
    n_initial: int
    n_used: int
    clipped: int
    kept_mask: np.ndarray
    message: str | None = None

    def to_report(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "scale": self.scale,
            "ratio_mad": self.ratio_mad,
            "log_ratio_sigma": self.log_ratio_sigma,
            "n_initial": self.n_initial,
            "n_used": self.n_used,
            "clipped": self.clipped,
            "message": self.message,
        }


def finite_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def median_star_fwhm(stars: Iterable[object], fallback: float = 3.0) -> float:
    values = []
    for star in stars:
        value = finite_float(getattr(star, "fwhm", None))
        if value is not None and value > 0.0:
            values.append(value)
    if not values:
        return fallback
    return float(np.median(np.asarray(values, dtype=np.float64)))


def siril_to_array_y(y: float, height: int) -> float:
    return float((height - 1) - y)


def star_xy(star: object) -> tuple[float, float]:
    return float(getattr(star, "x")), float(getattr(star, "y"))


def resolve_radii(
    *,
    fwhm: float | None,
    fallback_fwhm: float,
    aperture_radius: float | None,
    aperture_fwhm_factor: float,
    aperture_radius_min: float,
    aperture_radius_max: float,
    annulus_inner_radius: float | None,
    annulus_outer_radius: float | None,
    annulus_inner_fwhm_factor: float,
    annulus_outer_fwhm_factor: float,
) -> ApertureRadii:
    fwhm_value = fwhm if fwhm is not None and fwhm > 0.0 else fallback_fwhm
    if aperture_radius is None:
        aperture = aperture_fwhm_factor * fwhm_value
        aperture = min(aperture_radius_max, max(aperture_radius_min, aperture))
    else:
        aperture = aperture_radius

    inner = annulus_inner_radius if annulus_inner_radius is not None else annulus_inner_fwhm_factor * fwhm_value
    outer = annulus_outer_radius if annulus_outer_radius is not None else annulus_outer_fwhm_factor * fwhm_value
    inner = max(inner, aperture + 1.0)
    outer = max(outer, inner + 1.0)
    return ApertureRadii(aperture=float(aperture), annulus_inner=float(inner), annulus_outer=float(outer))


def measure_aperture_flux(
    data: np.ndarray,
    *,
    x: float,
    y: float,
    radii: ApertureRadii,
    saturation_threshold: float | None,
) -> PhotometryResult:
    height, width = data.shape
    flags: list[str] = []
    outer = radii.annulus_outer
    x0 = int(math.floor(x - outer))
    x1 = int(math.ceil(x + outer))
    y0 = int(math.floor(y - outer))
    y1 = int(math.ceil(y + outer))
    if x0 < 0 or y0 < 0 or x1 >= width or y1 >= height:
        flags.append("edge")
        return PhotometryResult(None, None, None, None, 0, 0, radii, tuple(flags))

    yy, xx = np.ogrid[y0 : y1 + 1, x0 : x1 + 1]
    radius2 = (xx - x) ** 2 + (yy - y) ** 2
    aperture_mask = radius2 <= radii.aperture * radii.aperture
    annulus_mask = (radius2 >= radii.annulus_inner * radii.annulus_inner) & (
        radius2 <= radii.annulus_outer * radii.annulus_outer
    )
    aperture_pixels = np.asarray(data[y0 : y1 + 1, x0 : x1 + 1][aperture_mask], dtype=np.float64)
    annulus_pixels = np.asarray(data[y0 : y1 + 1, x0 : x1 + 1][annulus_mask], dtype=np.float64)
    if aperture_pixels.size == 0:
        flags.append("empty_aperture")
    if annulus_pixels.size == 0:
        flags.append("empty_annulus")
    if flags:
        return PhotometryResult(None, None, None, None, int(aperture_pixels.size), int(annulus_pixels.size), radii, tuple(flags))

    if not np.isfinite(aperture_pixels).all() or not np.isfinite(annulus_pixels).all():
        flags.append("nonfinite_pixel")
    if saturation_threshold is not None:
        if np.max(aperture_pixels) >= saturation_threshold or np.max(annulus_pixels) >= saturation_threshold:
            flags.append("saturated")
    if flags:
        peak = finite_float(np.nanmax(aperture_pixels)) if aperture_pixels.size else None
        return PhotometryResult(
            None,
            None,
            peak,
            None,
            int(aperture_pixels.size),
            int(annulus_pixels.size),
            radii,
            tuple(flags),
        )

    background = float(np.median(annulus_pixels))
    flux = float(np.sum(aperture_pixels - background))
    peak = float(np.max(aperture_pixels))
    noise_per_pixel = float(np.std(annulus_pixels, ddof=1)) if annulus_pixels.size > 1 else 0.0
    if noise_per_pixel > 0.0:
        snr = flux / (noise_per_pixel * math.sqrt(float(aperture_pixels.size)))
    else:
        snr = math.inf if flux > 0.0 else 0.0
    return PhotometryResult(
        flux=flux,
        background=background,
        peak=peak,
        snr=float(snr),
        aperture_pixels=int(aperture_pixels.size),
        annulus_pixels=int(annulus_pixels.size),
        radii=radii,
        flags=tuple(flags),
    )


def closest_distance_to_other_star(stars: list[object], index: int) -> float:
    if len(stars) <= 1:
        return math.inf
    x, y = star_xy(stars[index])
    best = math.inf
    for other_index, star in enumerate(stars):
        if other_index == index:
            continue
        ox, oy = star_xy(star)
        distance = math.hypot(ox - x, oy - y)
        if distance < best:
            best = distance
    return best


def match_star_centers(
    reference_stars: list[object],
    target_stars: list[object],
    target_to_reference_h: np.ndarray,
    *,
    match_radius: float,
) -> list[StarMatch]:
    if not reference_stars or not target_stars:
        return []

    reference_points = np.array([star_xy(star) for star in reference_stars], dtype=np.float64)
    target_points = np.array([star_xy(star) for star in target_stars], dtype=np.float64)
    transformed = apply_homography(target_to_reference_h, target_points)
    candidates: list[tuple[float, int, int]] = []
    for target_index, point in enumerate(transformed):
        if not np.isfinite(point).all():
            continue
        deltas = reference_points - point
        distances = np.sqrt(np.sum(deltas * deltas, axis=1))
        reference_index = int(np.argmin(distances))
        distance = float(distances[reference_index])
        if distance <= match_radius:
            candidates.append((distance, reference_index, target_index))

    matches: list[StarMatch] = []
    used_reference: set[int] = set()
    used_target: set[int] = set()
    for distance, reference_index, target_index in sorted(candidates, key=lambda item: item[0]):
        if reference_index in used_reference or target_index in used_target:
            continue
        used_reference.add(reference_index)
        used_target.add(target_index)
        ref_star = reference_stars[reference_index]
        target_star = target_stars[target_index]
        x_a, y_a = star_xy(ref_star)
        x_b, y_b = star_xy(target_star)
        matches.append(
            StarMatch(
                reference_index=reference_index,
                target_index=target_index,
                x_a=x_a,
                y_a=y_a,
                x_b=x_b,
                y_b=y_b,
                x_b_registered=float(transformed[target_index, 0]),
                y_b_registered=float(transformed[target_index, 1]),
                distance_px=distance,
                fwhm_a=finite_float(getattr(ref_star, "fwhm", None)),
                fwhm_b=finite_float(getattr(target_star, "fwhm", None)),
            )
        )
    return matches


def star_matchability_summary(
    reference_stars: list[object],
    target_stars: list[object],
    target_to_reference_h: np.ndarray,
    *,
    match_radius: float,
) -> dict[str, object]:
    if not reference_stars or not target_stars:
        return {
            "reference_stars": len(reference_stars),
            "target_stars": len(target_stars),
            "finite_transformed_target_stars": 0,
            "nearest_distance_px": {},
            "within_radius_before_unique_matching": 0,
            "unique_matches_within_radius": 0,
            "within_radius_fraction": 0.0,
        }

    reference_points = np.array([star_xy(star) for star in reference_stars], dtype=np.float64)
    target_points = np.array([star_xy(star) for star in target_stars], dtype=np.float64)
    transformed = apply_homography(target_to_reference_h, target_points)
    finite = np.isfinite(transformed).all(axis=1)
    finite_transformed = transformed[finite]
    if finite_transformed.size == 0:
        return {
            "reference_stars": len(reference_stars),
            "target_stars": len(target_stars),
            "finite_transformed_target_stars": 0,
            "nearest_distance_px": {},
            "within_radius_before_unique_matching": 0,
            "unique_matches_within_radius": 0,
            "within_radius_fraction": 0.0,
        }

    nearest_distances: list[float] = []
    nearest_indices: list[int] = []
    chunk_size = 128
    for start in range(0, len(finite_transformed), chunk_size):
        chunk = finite_transformed[start : start + chunk_size]
        deltas = chunk[:, None, :] - reference_points[None, :, :]
        distances = np.sqrt(np.sum(deltas * deltas, axis=2))
        chunk_indices = np.argmin(distances, axis=1)
        nearest_indices.extend(int(value) for value in chunk_indices)
        nearest_distances.extend(float(distances[row_index, ref_index]) for row_index, ref_index in enumerate(chunk_indices))

    distance_array = np.asarray(nearest_distances, dtype=np.float64)
    finite_target_indices = np.flatnonzero(finite)
    candidate_indices = [i for i, distance in enumerate(nearest_distances) if distance <= match_radius]
    used_reference: set[int] = set()
    used_target: set[int] = set()
    for local_index in sorted(candidate_indices, key=lambda index: nearest_distances[index]):
        reference_index = nearest_indices[local_index]
        target_index = int(finite_target_indices[local_index])
        if reference_index in used_reference or target_index in used_target:
            continue
        used_reference.add(reference_index)
        used_target.add(target_index)

    thresholds = (2.0, 5.0, 10.0, 25.0, 50.0, 100.0)
    return {
        "reference_stars": len(reference_stars),
        "target_stars": len(target_stars),
        "finite_transformed_target_stars": int(finite.sum()),
        "nearest_distance_px": {
            "min": float(np.min(distance_array)),
            "p10": float(np.percentile(distance_array, 10)),
            "p25": float(np.percentile(distance_array, 25)),
            "median": float(np.median(distance_array)),
            "p75": float(np.percentile(distance_array, 75)),
            "p90": float(np.percentile(distance_array, 90)),
            "max": float(np.max(distance_array)),
        },
        "within_threshold_counts": {f"{threshold:g}px": int(np.sum(distance_array <= threshold)) for threshold in thresholds},
        "match_radius_px": match_radius,
        "within_radius_before_unique_matching": int(np.sum(distance_array <= match_radius)),
        "unique_matches_within_radius": len(used_target),
        "within_radius_fraction": float(len(used_target) / len(target_stars)) if target_stars else 0.0,
    }


def analyze_matches(
    *,
    matches: list[StarMatch],
    reference_stars: list[object],
    target_stars: list[object],
    data_a: np.ndarray,
    data_b: np.ndarray,
    args: argparse.Namespace,
) -> list[FluxRow]:
    height_a, _width_a = data_a.shape
    height_b, _width_b = data_b.shape
    fallback_fwhm_a = median_star_fwhm(reference_stars)
    fallback_fwhm_b = median_star_fwhm(target_stars)
    rows: list[FluxRow] = []
    for match_id, match in enumerate(matches, start=1):
        fwhm_a = match.fwhm_a if match.fwhm_a is not None else fallback_fwhm_a
        fwhm_b = match.fwhm_b if match.fwhm_b is not None else fallback_fwhm_b
        radii_a = resolve_radii(
            fwhm=fwhm_a,
            fallback_fwhm=fallback_fwhm_a,
            aperture_radius=args.aperture_radius,
            aperture_fwhm_factor=args.aperture_fwhm_factor,
            aperture_radius_min=args.aperture_radius_min,
            aperture_radius_max=args.aperture_radius_max,
            annulus_inner_radius=args.annulus_inner_radius,
            annulus_outer_radius=args.annulus_outer_radius,
            annulus_inner_fwhm_factor=args.annulus_inner_fwhm_factor,
            annulus_outer_fwhm_factor=args.annulus_outer_fwhm_factor,
        )
        radii_b = resolve_radii(
            fwhm=fwhm_b,
            fallback_fwhm=fallback_fwhm_b,
            aperture_radius=args.aperture_radius,
            aperture_fwhm_factor=args.aperture_fwhm_factor,
            aperture_radius_min=args.aperture_radius_min,
            aperture_radius_max=args.aperture_radius_max,
            annulus_inner_radius=args.annulus_inner_radius,
            annulus_outer_radius=args.annulus_outer_radius,
            annulus_inner_fwhm_factor=args.annulus_inner_fwhm_factor,
            annulus_outer_fwhm_factor=args.annulus_outer_fwhm_factor,
        )
        phot_a = measure_aperture_flux(
            data_a,
            x=match.x_a,
            y=siril_to_array_y(match.y_a, height_a),
            radii=radii_a,
            saturation_threshold=args.saturation_threshold,
        )
        phot_b = measure_aperture_flux(
            data_b,
            x=match.x_b,
            y=siril_to_array_y(match.y_b, height_b),
            radii=radii_b,
            saturation_threshold=args.saturation_threshold,
        )
        flags = [f"a_{flag}" for flag in phot_a.flags] + [f"b_{flag}" for flag in phot_b.flags]

        isolation_radius_a = args.isolation_radius or args.isolation_radius_factor * fwhm_a
        isolation_radius_b = args.isolation_radius or args.isolation_radius_factor * fwhm_b
        if closest_distance_to_other_star(reference_stars, match.reference_index) < isolation_radius_a:
            flags.append("a_close_neighbor")
        if closest_distance_to_other_star(target_stars, match.target_index) < isolation_radius_b:
            flags.append("b_close_neighbor")

        if phot_a.flux is not None and phot_a.flux <= 0.0:
            flags.append("a_nonpositive_flux")
        if phot_b.flux is not None and phot_b.flux <= 0.0:
            flags.append("b_nonpositive_flux")
        if phot_a.flux is not None and args.min_flux is not None and phot_a.flux < args.min_flux:
            flags.append("a_below_min_flux")
        if phot_b.flux is not None and args.min_flux is not None and phot_b.flux < args.min_flux:
            flags.append("b_below_min_flux")
        if phot_a.flux is not None and args.max_flux is not None and phot_a.flux > args.max_flux:
            flags.append("a_above_max_flux")
        if phot_b.flux is not None and args.max_flux is not None and phot_b.flux > args.max_flux:
            flags.append("b_above_max_flux")
        if phot_a.snr is not None and phot_a.snr < args.min_snr:
            flags.append("a_low_snr")
        if phot_b.snr is not None and phot_b.snr < args.min_snr:
            flags.append("b_low_snr")

        rows.append(FluxRow(match_id=match_id, match=match, phot_a=phot_a, phot_b=phot_b, flags=flags))
    return rows


def robust_scale_fit(
    flux_a: Iterable[float],
    flux_b: Iterable[float],
    *,
    clip_sigma: float = 2.5,
    max_iterations: int = 6,
    min_points: int = 5,
) -> RobustScaleFit:
    a = np.asarray(list(flux_a), dtype=np.float64)
    b = np.asarray(list(flux_b), dtype=np.float64)
    valid = np.isfinite(a) & np.isfinite(b) & (a > 0.0) & (b > 0.0)
    if int(valid.sum()) < min_points:
        return RobustScaleFit(False, None, None, None, int(valid.sum()), 0, 0, np.zeros(a.shape, dtype=bool), "too_few_points")

    ratios = b[valid] / a[valid]
    log_ratios = np.log(ratios)
    kept_local = np.ones(log_ratios.shape, dtype=bool)
    for _iteration in range(max_iterations):
        values = log_ratios[kept_local]
        if values.size < min_points:
            break
        median = float(np.median(values))
        mad = float(np.median(np.abs(values - median)))
        sigma = 1.4826 * mad
        if sigma <= 0.0 or not math.isfinite(sigma):
            tolerance = max(1e-12, abs(median) * 1e-12)
            next_kept = np.abs(log_ratios - median) <= tolerance
            if int(next_kept.sum()) >= min_points and not np.array_equal(next_kept, kept_local):
                kept_local = next_kept
            break
        next_kept = np.abs(log_ratios - median) <= clip_sigma * sigma
        if np.array_equal(next_kept, kept_local):
            break
        kept_local = next_kept

    if int(kept_local.sum()) < min_points:
        return RobustScaleFit(
            False,
            None,
            None,
            None,
            int(valid.sum()),
            int(kept_local.sum()),
            int(valid.sum() - kept_local.sum()),
            np.zeros(a.shape, dtype=bool),
            "too_few_points_after_clipping",
        )

    final_ratios = ratios[kept_local]
    final_log_ratios = log_ratios[kept_local]
    scale = float(np.exp(np.median(final_log_ratios)))
    ratio_mad = float(1.4826 * np.median(np.abs(final_ratios - np.median(final_ratios))))
    log_ratio_sigma = float(1.4826 * np.median(np.abs(final_log_ratios - np.median(final_log_ratios))))
    kept_mask = np.zeros(a.shape, dtype=bool)
    valid_indices = np.flatnonzero(valid)
    kept_mask[valid_indices[kept_local]] = True
    return RobustScaleFit(
        True,
        scale,
        ratio_mad,
        log_ratio_sigma,
        int(valid.sum()),
        int(kept_local.sum()),
        int(valid.sum() - kept_local.sum()),
        kept_mask,
        None,
    )


def free_intercept_fit(flux_a: np.ndarray, flux_b: np.ndarray) -> dict[str, float | int | None]:
    if flux_a.size < 2:
        return {
            "slope": None,
            "intercept": None,
            "intercept_fraction_of_median_flux_b": None,
            "r_squared": None,
            "n_used": int(flux_a.size),
        }
    design = np.column_stack([flux_a, np.ones(flux_a.shape)])
    slope, intercept = np.linalg.lstsq(design, flux_b, rcond=None)[0]
    median_flux_b = float(np.median(flux_b))
    intercept_fraction = float(intercept / median_flux_b) if median_flux_b != 0.0 else None
    predicted = slope * flux_a + intercept
    return {
        "slope": float(slope),
        "intercept": float(intercept),
        "intercept_fraction_of_median_flux_b": intercept_fraction,
        "r_squared": coefficient_of_determination(flux_b, predicted),
        "n_used": int(flux_a.size),
    }


def coefficient_of_determination(observed: np.ndarray, predicted: np.ndarray) -> float | None:
    observed = np.asarray(observed, dtype=np.float64)
    predicted = np.asarray(predicted, dtype=np.float64)
    valid = np.isfinite(observed) & np.isfinite(predicted)
    if int(valid.sum()) < 2:
        return None
    y = observed[valid]
    y_hat = predicted[valid]
    total_sum_squares = float(np.sum((y - float(np.mean(y))) ** 2))
    if total_sum_squares <= 0.0:
        return None
    residual_sum_squares = float(np.sum((y - y_hat) ** 2))
    return float(1.0 - residual_sum_squares / total_sum_squares)


def through_origin_least_squares(flux_a: np.ndarray, flux_b: np.ndarray) -> float | None:
    denominator = float(np.sum(flux_a * flux_a))
    if denominator <= 0.0:
        return None
    return float(np.sum(flux_a * flux_b) / denominator)


def apply_robust_fit(rows: list[FluxRow], *, args: argparse.Namespace) -> dict[str, object]:
    candidate_indices = [
        index
        for index, row in enumerate(rows)
        if not row.flags and row.phot_a.flux is not None and row.phot_b.flux is not None
    ]
    flux_a = [float(rows[index].phot_a.flux) for index in candidate_indices]
    flux_b = [float(rows[index].phot_b.flux) for index in candidate_indices]
    scale_fit = robust_scale_fit(
        flux_a,
        flux_b,
        clip_sigma=args.clip_sigma,
        max_iterations=args.clip_iterations,
        min_points=args.min_fit_stars,
    )

    for row in rows:
        row.used_for_fit = False
    if scale_fit.ok:
        for local_index, row_index in enumerate(candidate_indices):
            if scale_fit.kept_mask[local_index]:
                rows[row_index].used_for_fit = True
            else:
                rows[row_index].flags.append("ratio_outlier")

    used_rows = [row for row in rows if row.used_for_fit and row.phot_a.flux is not None and row.phot_b.flux is not None]
    used_flux_a = np.asarray([row.phot_a.flux for row in used_rows], dtype=np.float64)
    used_flux_b = np.asarray([row.phot_b.flux for row in used_rows], dtype=np.float64)
    robust_report = scale_fit.to_report()
    if scale_fit.scale is not None:
        robust_report["r_squared"] = coefficient_of_determination(used_flux_b, float(scale_fit.scale) * used_flux_a)
    else:
        robust_report["r_squared"] = None
    through_origin_scale = through_origin_least_squares(used_flux_a, used_flux_b)
    free_fit = free_intercept_fit(used_flux_a, used_flux_b)
    report = {
        "robust_median_ratio": robust_report,
        "through_origin_least_squares_scale": through_origin_scale,
        "through_origin_least_squares_fit": {
            "scale": through_origin_scale,
            "r_squared": coefficient_of_determination(used_flux_b, through_origin_scale * used_flux_a)
            if through_origin_scale is not None
            else None,
            "n_used": int(used_flux_a.size),
        },
        "free_intercept_fit": free_fit,
    }
    intercept_fraction = free_fit.get("intercept_fraction_of_median_flux_b")
    if intercept_fraction is not None:
        report["intercept_warning"] = abs(float(intercept_fraction)) > args.intercept_warning_fraction
    else:
        report["intercept_warning"] = None
    return report


def count_rejection_flags(rows: list[FluxRow]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        for flag in row.flags:
            counts[flag] = counts.get(flag, 0) + 1
    return dict(sorted(counts.items()))


def write_csv(rows: list[FluxRow], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row_to_csv_dict(row))


def optional_float(value: float | None) -> str | float:
    if value is None:
        return ""
    return float(value)


def row_to_csv_dict(row: FluxRow) -> dict[str, object]:
    return {
        "match_id": row.match_id,
        "used_for_fit": int(row.used_for_fit),
        "flags": ";".join(row.flags),
        "x_a": row.match.x_a,
        "y_a": row.match.y_a,
        "x_b": row.match.x_b,
        "y_b": row.match.y_b,
        "x_b_registered": row.match.x_b_registered,
        "y_b_registered": row.match.y_b_registered,
        "match_distance_px": row.match.distance_px,
        "fwhm_a": optional_float(row.match.fwhm_a),
        "fwhm_b": optional_float(row.match.fwhm_b),
        "aperture_radius_a": row.phot_a.radii.aperture,
        "annulus_inner_a": row.phot_a.radii.annulus_inner,
        "annulus_outer_a": row.phot_a.radii.annulus_outer,
        "aperture_radius_b": row.phot_b.radii.aperture,
        "annulus_inner_b": row.phot_b.radii.annulus_inner,
        "annulus_outer_b": row.phot_b.radii.annulus_outer,
        "flux_a": optional_float(row.phot_a.flux),
        "flux_b": optional_float(row.phot_b.flux),
        "ratio_b_over_a": optional_float(row.ratio),
        "background_a": optional_float(row.phot_a.background),
        "background_b": optional_float(row.phot_b.background),
        "peak_a": optional_float(row.phot_a.peak),
        "peak_b": optional_float(row.phot_b.peak),
        "snr_a": optional_float(row.phot_a.snr),
        "snr_b": optional_float(row.phot_b.snr),
        "aperture_pixels_a": row.phot_a.aperture_pixels,
        "aperture_pixels_b": row.phot_b.aperture_pixels,
        "annulus_pixels_a": row.phot_a.annulus_pixels,
        "annulus_pixels_b": row.phot_b.annulus_pixels,
    }


def percentile_axis_limit(values: Iterable[float], percentile: float) -> tuple[float | None, float | None]:
    finite = np.asarray([float(value) for value in values if math.isfinite(float(value))], dtype=np.float64)
    if finite.size == 0:
        return None, None
    if percentile <= 0.0 or percentile >= 100.0:
        upper = float(np.max(finite))
    else:
        upper = float(np.percentile(finite, percentile))
    if not math.isfinite(upper):
        return None, None
    lower = 0.0 if float(np.min(finite)) >= 0.0 else float(np.min(finite))
    if upper <= lower:
        upper = float(np.max(finite))
    if upper <= lower:
        return None, None
    padding = 0.05 * (upper - lower)
    return lower, upper + padding


def padded_axis_limit(values: Iterable[float]) -> tuple[float | None, float | None]:
    finite = np.asarray([float(value) for value in values if math.isfinite(float(value))], dtype=np.float64)
    if finite.size == 0:
        return None, None
    lower = float(np.min(finite))
    upper = float(np.max(finite))
    if lower == upper:
        padding = max(1.0, abs(lower) * 0.05)
    else:
        padding = 0.05 * (upper - lower)
    return lower - padding, upper + padding


def residual_axis_limit_for_visible_points(
    rows: list[FluxRow],
    *,
    scale: float,
    x_limits: tuple[float | None, float | None],
    y_limits: tuple[float | None, float | None],
) -> tuple[float | None, float | None]:
    residuals: list[float] = []
    for row in rows:
        if row.phot_a.flux is None or row.phot_b.flux is None:
            continue
        flux_a = float(row.phot_a.flux)
        flux_b = float(row.phot_b.flux)
        if x_limits[0] is not None and flux_a < x_limits[0]:
            continue
        if x_limits[1] is not None and flux_a > x_limits[1]:
            continue
        if y_limits[0] is not None and flux_b < y_limits[0]:
            continue
        if y_limits[1] is not None and flux_b > y_limits[1]:
            continue
        residuals.append(flux_b - scale * flux_a)
    return padded_axis_limit(residuals)


def plot_flux_scatter(
    rows: list[FluxRow],
    fit_report: dict[str, object],
    path: Path,
    *,
    axis_percentile: float = 95.0,
) -> None:
    measured = [row for row in rows if row.phot_a.flux is not None and row.phot_b.flux is not None]
    used = [row for row in measured if row.used_for_fit]
    rejected = [row for row in measured if not row.used_for_fit]
    fig, (ax, residual_ax) = plt.subplots(
        2,
        1,
        figsize=(8.5, 8.0),
        sharex=True,
        gridspec_kw={"height_ratios": [3, 1]},
    )
    if rejected:
        ax.scatter(
            [row.phot_a.flux for row in rejected],
            [row.phot_b.flux for row in rejected],
            s=10,
            c="#a0a0a0",
            alpha=0.6,
            label="rejected",
        )
    if used:
        ax.scatter(
            [row.phot_a.flux for row in used],
            [row.phot_b.flux for row in used],
            s=8,
            c="#1f77b4",
            alpha=0.8,
            label="used",
        )

    robust = fit_report.get("robust_median_ratio", {})
    scale = robust.get("scale") if isinstance(robust, dict) else None
    x_values = np.asarray([row.phot_a.flux for row in measured if row.phot_a.flux is not None], dtype=np.float64)
    x_limits = percentile_axis_limit((row.phot_a.flux for row in measured if row.phot_a.flux is not None), axis_percentile)
    y_limits = percentile_axis_limit((row.phot_b.flux for row in measured if row.phot_b.flux is not None), axis_percentile)
    if x_values.size > 0:
        x_line = np.linspace(float(np.min(x_values)), float(np.max(x_values)), 200)
        if scale is not None:
            scale_value = float(scale)
            y_line = scale_value * x_line
            robust_r_squared = robust.get("r_squared") if isinstance(robust, dict) else None
            robust_label = f"robust scale {scale_value:.5g}"
            if robust_r_squared is not None:
                robust_label += f", R^2 {float(robust_r_squared):.4f}"
            ax.plot(x_line, y_line, color="#d62728", linewidth=1, label=robust_label)
            if used:
                residuals = [row.phot_b.flux - scale_value * row.phot_a.flux for row in used]
                residual_ax.scatter([row.phot_a.flux for row in used], residuals, s=14, c="#1f77b4", alpha=0.8)
                residual_ax.axhline(0.0, color="#555555", linewidth=1)
                residual_limits = residual_axis_limit_for_visible_points(
                    used,
                    scale=scale_value,
                    x_limits=x_limits,
                    y_limits=y_limits,
                )
                if residual_limits[0] is not None and residual_limits[1] is not None:
                    residual_ax.set_ylim(residual_limits)
        free_fit = fit_report.get("free_intercept_fit", {})
        if isinstance(free_fit, dict) and free_fit.get("slope") is not None and free_fit.get("intercept") is not None:
            y_free = float(free_fit["slope"]) * x_line + float(free_fit["intercept"])
            free_label = "free intercept fit"
            if free_fit.get("r_squared") is not None:
                free_label += f", R^2 {float(free_fit['r_squared']):.4f}"
            ax.plot(x_line, y_free, color="#2ca02c", linestyle="--", linewidth=0.75, label=free_label)

    if x_limits[0] is not None and x_limits[1] is not None:
        ax.set_xlim(x_limits)
    if y_limits[0] is not None and y_limits[1] is not None:
        ax.set_ylim(y_limits)

    ax.set_ylabel("Image B aperture flux")
    ax.set_title("Matched Star Flux Comparison")
    ax.grid(True, alpha=0.25)
    ax.legend(loc="best")
    residual_ax.set_xlabel("Image A aperture flux")
    residual_ax.set_ylabel("B - scale*A")
    residual_ax.grid(True, alpha=0.25)
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=150)
    plt.close(fig)


def read_fits_data(path: Path) -> np.ndarray:
    with fits.open(path, memmap=False) as hdul:
        data = np.asarray(hdul[0].data, dtype=np.float64)
    if data.ndim != 2:
        raise ValueError(f"{path} is not a 2D FITS image")
    return data


def run_flux_findstar(
    source: Path,
    star_list: Path,
    siril_path: str,
    timeout: float,
    *,
    mode: str,
) -> dict[str, object]:
    if mode not in FINDSTAR_MODES:
        raise ValueError(f"Unknown findstar mode: {mode}")

    star_list.parent.mkdir(parents=True, exist_ok=True)
    if star_list.exists():
        star_list.unlink()
    output_name = star_list.name
    command_line = LNC_TUNED_FINDSTAR_COMMAND if mode == "lnc-tuned" else None
    setfindstar_block = f"{command_line}\n" if command_line is not None else ""
    script = f"""requires 1.2.0
load {siril_quote(source)}
{setfindstar_block}findstar -out={output_name}
close
"""
    result = run_siril(
        siril_path,
        star_list.parent,
        script,
        context=f"detecting stars in {source.name} ({mode})",
        timeout=timeout,
    )
    if not star_list.exists() or star_list.stat().st_size == 0:
        raise FileNotFoundError(f"Siril did not write a star list: {star_list}")
    report: dict[str, object] = dict(parse_siril_findstar_report(f"{result.stdout}\n{result.stderr}"))
    report["findstar_mode"] = mode
    report["setfindstar_command"] = command_line
    return report


def resolve_existing_image_path(path: Path, *, label: str) -> Path:
    expanded = path.expanduser()
    try:
        resolved = expanded.resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"{label} not found: {path} (cwd: {Path.cwd()})") from exc
    if not resolved.is_file():
        raise FileNotFoundError(f"{label} is not a file: {path} -> {resolved}")
    return resolved


def sanitize_threshold(value: float | None) -> float | None:
    if value is None or value < 0.0:
        return None
    return value


def prepare_temp_dir(output_dir: Path, keep_temp: bool):
    if keep_temp:
        temp_dir = Path(tempfile.mkdtemp(prefix="temp-", dir=output_dir))
        return None, temp_dir
    context = tempfile.TemporaryDirectory(prefix="star-flux-")
    return context, Path(context.name)


def stage_fits_for_siril(source: Path, temp_dir: Path, label: str) -> tuple[Path, dict[str, object]]:
    """Give Siril a short path without spaces or symlinks."""
    temp_dir.mkdir(parents=True, exist_ok=True)
    staged = temp_dir / f"{label}.fit"
    if staged.exists():
        staged.unlink()
    try:
        os.link(source, staged)
        method = "hardlink"
    except OSError:
        shutil.copy2(source, staged)
        method = "copy"
    return staged, {
        "staged_for_siril": True,
        "staging_method": method,
        "source_path": str(source),
        "staged_path": str(staged),
    }


def prepare_siril_input(
    source: Path,
    *,
    temp_dir: Path,
    siril_path: str,
    timeout: float,
    label: str,
) -> tuple[Path, dict[str, object]]:
    normalized, prepare_report = normalize_input_path(source, temp_dir, siril_path, timeout)
    staged, stage_report = stage_fits_for_siril(normalized, temp_dir, label)
    return staged, {**prepare_report, **stage_report}


def run_registration_and_detection(
    *,
    image_a: Path,
    image_b: Path,
    output_dir: Path,
    temp_dir: Path,
    siril_path: str,
    args: argparse.Namespace,
) -> dict[str, object]:
    siril_reports: dict[str, object] = {}
    image_a_fits, prepare_a_report = prepare_siril_input(
        image_a,
        temp_dir=temp_dir,
        siril_path=siril_path,
        timeout=args.timeout,
        label="image_a",
    )
    image_b_fits, prepare_b_report = prepare_siril_input(
        image_b,
        temp_dir=temp_dir,
        siril_path=siril_path,
        timeout=args.timeout,
        label="image_b",
    )
    siril_reports["image_a_input"] = prepare_a_report
    siril_reports["image_b_input"] = prepare_b_report

    star_list_a = output_dir / "image_a_stars.lst"
    star_list_b = output_dir / "image_b_stars.lst"
    siril_reports["image_a_findstar"] = run_flux_findstar(
        image_a_fits,
        star_list_a,
        siril_path,
        args.timeout,
        mode=args.findstar_mode,
    )
    siril_reports["image_b_findstar"] = run_flux_findstar(
        image_b_fits,
        star_list_b,
        siril_path,
        args.timeout,
        mode=args.findstar_mode,
    )
    stars_a = parse_star_list(star_list_a)
    stars_b = parse_star_list(star_list_b)

    registration_errors: dict[str, str] = {}
    sequence = None
    registration_report = None
    siril_h = None
    transform_validation = None
    for transform_type in registration_transform_candidates(args.registration_transform):
        try:
            sequence, registration_report = run_two_pass_registration(
                ref_fits=image_a_fits,
                target_fits=image_b_fits,
                temp_dir=temp_dir,
                siril_path=siril_path,
                transform_type=transform_type,
                timeout=args.timeout,
            )
            siril_h, transform_validation = validate_target_to_reference_matrix(
                sequence=sequence,
                ref_stars=stars_a,
                target_stars=stars_b,
                max_stars=args.validation_stars,
            )
            transform_validation["registration_transform"] = transform_type
            transform_validation["photometry_star_matchability"] = star_matchability_summary(
                stars_a,
                stars_b,
                siril_h,
                match_radius=args.match_radius,
            )
            if transform_type != args.registration_transform:
                transform_validation["fallback_from"] = args.registration_transform
                transform_validation["fallback_errors"] = registration_errors
            siril_reports[f"registration_{transform_type}"] = registration_report
            break
        except (RuntimeError, ValueError, np.linalg.LinAlgError) as exc:
            registration_errors[transform_type] = f"{type(exc).__name__}: {exc}"
            log(f"[StarFlux] Registration transform {transform_type} failed: {exc}")

    if sequence is None or registration_report is None or siril_h is None or transform_validation is None:
        raise RuntimeError(f"All registration transforms failed: {registration_errors}")

    width_a, height_a = read_shape(image_a_fits)
    width_b, height_b = read_shape(image_b_fits)
    array_h = siril_to_array_homography(siril_h, reference_height=height_a, target_height=height_b)
    return {
        "image_a_fits": image_a_fits,
        "image_b_fits": image_b_fits,
        "stars_a": stars_a,
        "stars_b": stars_b,
        "siril_target_to_reference": siril_h,
        "array_target_to_reference": array_h,
        "siril_reports": siril_reports,
        "registration": {
            "validation": transform_validation,
            "sequence": {
                "path": sequence["path"],
                "sequence_name": sequence["sequence_name"],
                "reference_image": sequence["reference_image"],
                "image_sizes": sequence["image_sizes"],
            },
            "image_a_shape": {"width": width_a, "height": height_a},
            "image_b_shape": {"width": width_b, "height": height_b},
        },
    }


def run_comparison(args: argparse.Namespace) -> dict[str, object]:
    start = time.perf_counter()
    image_a = resolve_existing_image_path(args.image_a, label="image_a")
    image_b = resolve_existing_image_path(args.image_b, label="image_b")
    output_dir = args.output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    args.saturation_threshold = sanitize_threshold(args.saturation_threshold)
    siril_path = find_siril_path(args.siril_path)
    log(f"[StarFlux] Siril: {siril_path}")

    temp_context, temp_dir = prepare_temp_dir(output_dir, args.keep_temp)
    csv_path = output_dir / "matched_star_fluxes.csv"
    json_path = output_dir / "flux_compare_report.json"
    plot_path = output_dir / "flux_scatter.png"

    try:
        registration_data = run_registration_and_detection(
            image_a=image_a,
            image_b=image_b,
            output_dir=output_dir,
            temp_dir=temp_dir,
            siril_path=siril_path,
            args=args,
        )
        stars_a = registration_data["stars_a"]
        stars_b = registration_data["stars_b"]
        siril_h = registration_data["siril_target_to_reference"]
        matches = match_star_centers(stars_a, stars_b, siril_h, match_radius=args.match_radius)
        data_a = read_fits_data(registration_data["image_a_fits"])
        data_b = read_fits_data(registration_data["image_b_fits"])
        rows = analyze_matches(
            matches=matches,
            reference_stars=stars_a,
            target_stars=stars_b,
            data_a=data_a,
            data_b=data_b,
            args=args,
        )
        fit_report = apply_robust_fit(rows, args=args)
        write_csv(rows, csv_path)
        plot_flux_scatter(rows, fit_report, plot_path, axis_percentile=args.plot_axis_percentile)

        report: dict[str, object] = {
            "inputs": {"image_a": str(image_a), "image_b": str(image_b)},
            "outputs": {
                "csv": str(csv_path),
                "json": str(json_path),
                "plot": str(plot_path),
                "temp_dir": str(temp_dir) if args.keep_temp else None,
            },
            "parameters": parameters_report(args),
            "star_counts": {"image_a": len(stars_a), "image_b": len(stars_b)},
            "matching": {
                "match_radius_px": args.match_radius,
                "matched": len(matches),
            },
            "photometry": {
                "measured_rows": len(rows),
                "used_for_fit": sum(1 for row in rows if row.used_for_fit),
                "rejection_counts": count_rejection_flags(rows),
            },
            "fit": fit_report,
            "registration": registration_data["registration"],
            "transforms": {
                "siril_target_to_reference": matrix_to_list(registration_data["siril_target_to_reference"]),
                "array_target_to_reference": matrix_to_list(registration_data["array_target_to_reference"]),
            },
            "siril_reports": registration_data["siril_reports"],
            "elapsed_seconds": time.perf_counter() - start,
        }
        json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print_summary(report)
        return report
    finally:
        if temp_context is not None:
            temp_context.cleanup()


def parameters_report(args: argparse.Namespace) -> dict[str, object]:
    keys = (
        "registration_transform",
        "validation_stars",
        "match_radius",
        "aperture_radius",
        "aperture_fwhm_factor",
        "aperture_radius_min",
        "aperture_radius_max",
        "annulus_inner_radius",
        "annulus_outer_radius",
        "annulus_inner_fwhm_factor",
        "annulus_outer_fwhm_factor",
        "saturation_threshold",
        "isolation_radius",
        "isolation_radius_factor",
        "min_flux",
        "max_flux",
        "min_snr",
        "clip_sigma",
        "clip_iterations",
        "min_fit_stars",
        "intercept_warning_fraction",
        "plot_axis_percentile",
        "timeout",
        "keep_temp",
    )
    return {key: getattr(args, key) for key in keys}


def print_summary(report: dict[str, object]) -> None:
    outputs = report["outputs"]
    fit = report["fit"]["robust_median_ratio"]
    log("")
    log("Matched star flux comparison complete")
    log(f"  CSV:     {outputs['csv']}")
    log(f"  JSON:    {outputs['json']}")
    log(f"  Plot:    {outputs['plot']}")
    log("")
    log("Summary:")
    log(f"  Matched stars: {report['matching']['matched']}")
    log(f"  Used for fit:  {report['photometry']['used_for_fit']}")
    if fit["ok"]:
        log(f"  Scale B/A:     {fit['scale']:.6g}")
        log(f"  Ratio MAD:     {fit['ratio_mad']:.6g}")
    else:
        log(f"  Scale B/A:     unavailable ({fit['message']})")
    log(f"  Elapsed:       {format_seconds(float(report['elapsed_seconds']))}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Register two subs, match Siril-detected stars, measure local-background "
            "aperture fluxes, and report a robust B/A photometric scale."
        )
    )
    parser.add_argument("image_a", type=Path, help="Reference image for matching and x-axis fluxes.")
    parser.add_argument("image_b", type=Path, help="Target image for matching and y-axis fluxes.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("star_flux_compare"),
        help="Directory for matched_star_fluxes.csv, flux_compare_report.json, and flux_scatter.png.",
    )
    parser.add_argument("--siril-path", type=Path, help="Path to siril-cli or Siril executable.")
    parser.add_argument("--timeout", type=float, default=300.0, help="Per-Siril-command timeout in seconds.")
    parser.add_argument("--keep-temp", action="store_true", help="Keep temporary converted/registration files.")
    parser.add_argument(
        "--findstar-mode",
        choices=FINDSTAR_MODES,
        default="siril-default",
        help=(
            "Star detection settings for photometry matching. The default uses Siril's built-in findstar parameters; "
            "'lnc-tuned' preserves the older LNC mask-tuned setfindstar command."
        ),
    )
    parser.add_argument(
        "--registration-transform",
        choices=REGISTRATION_TRANSFORMS,
        default="homography",
        help="Initial Siril registration transform; lower-order fallbacks are attempted if needed.",
    )
    parser.add_argument("--validation-stars", type=int, default=1000, help="Stars used to validate transform direction.")
    parser.add_argument("--match-radius", type=float, default=2.0, help="Maximum post-registration match distance in pixels.")
    parser.add_argument("--aperture-radius", type=float, help="Fixed aperture radius in pixels.")
    parser.add_argument("--aperture-fwhm-factor", type=float, default=2.5, help="Aperture radius multiplier for FWHM.")
    parser.add_argument("--aperture-radius-min", type=float, default=3.0, help="Minimum auto aperture radius in pixels.")
    parser.add_argument("--aperture-radius-max", type=float, default=12.0, help="Maximum auto aperture radius in pixels.")
    parser.add_argument("--annulus-inner-radius", type=float, help="Fixed local-background annulus inner radius.")
    parser.add_argument("--annulus-outer-radius", type=float, help="Fixed local-background annulus outer radius.")
    parser.add_argument(
        "--annulus-inner-fwhm-factor",
        type=float,
        default=4.0,
        help="Annulus inner radius multiplier for FWHM.",
    )
    parser.add_argument(
        "--annulus-outer-fwhm-factor",
        type=float,
        default=6.0,
        help="Annulus outer radius multiplier for FWHM.",
    )
    parser.add_argument(
        "--saturation-threshold",
        type=float,
        default=65535.0,
        help="Reject stars with aperture/annulus pixels at or above this value; pass a negative value to disable.",
    )
    parser.add_argument("--isolation-radius", type=float, help="Fixed neighbor-rejection radius in pixels.")
    parser.add_argument(
        "--isolation-radius-factor",
        type=float,
        default=6.0,
        help="Neighbor-rejection radius multiplier for FWHM when --isolation-radius is omitted.",
    )
    parser.add_argument("--min-flux", type=float, default=0.0, help="Reject measured fluxes below this value.")
    parser.add_argument("--max-flux", type=float, help="Reject measured fluxes above this value.")
    parser.add_argument("--min-snr", type=float, default=5.0, help="Reject stars below this aperture SNR.")
    parser.add_argument("--clip-sigma", type=float, default=2.5, help="MAD-clipping threshold for log flux ratios.")
    parser.add_argument("--clip-iterations", type=int, default=6, help="Maximum robust clipping iterations.")
    parser.add_argument("--min-fit-stars", type=int, default=5, help="Minimum stars required for the robust scale fit.")
    parser.add_argument(
        "--intercept-warning-fraction",
        type=float,
        default=0.05,
        help="Warn in JSON when free-fit intercept exceeds this fraction of median flux B.",
    )
    parser.add_argument(
        "--plot-axis-percentile",
        type=float,
        default=95.0,
        help="Set scatter plot X/Y maxima from this percentile of measured fluxes; use 100 for full range.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    timer = StepTimer()
    args = parse_args(argv)
    timer.run("Compare matched star fluxes", lambda: run_comparison(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
