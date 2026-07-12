#!/usr/bin/env python3
"""Run group LNC directly on a Siril sequence directory."""

from __future__ import annotations

import argparse
import json
import logging
import multiprocessing as mp
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from astropy.io import fits

if __package__ is None or __package__ == "":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from lnc_registered_pair import find_siril_path, parse_siril_findstar_report, parse_star_list, run_siril
from lnc_star_scale import (
    FINDSTAR_MODES,
    LNC_TUNED_FINDSTAR_COMMAND,
    StarScaleOptions,
    estimate_star_scale_worker,
    initialize_star_scale_worker,
    run_lnc_findstar,
)


LNC_DIR = Path(__file__).resolve().parents[1]
LNC_GROUP_BINARY = LNC_DIR / "bin" / "lnc_group_subs"
FITS_SUFFIXES = (".fit", ".fits", ".fts")
LOGGER = logging.getLogger(__name__)
PHOTOMETRIC_MODELS = ("local-linear", "star-scale-additive")
DEFAULT_STAR_SCALE_WORKERS = max(1, min(96, max(1, (os.cpu_count() or 1) - 16)))
STAR_SCALE_MP_CONTEXT = mp.get_context("forkserver" if "forkserver" in mp.get_all_start_methods() else "spawn")


@contextmanager
def optional_semaphore(semaphore: Any | None):
    if semaphore is None:
        yield
        return
    semaphore.acquire()
    try:
        yield
    finally:
        semaphore.release()


@contextmanager
def timed_stage(timings: dict[str, float], name: str):
    started = time.perf_counter()
    try:
        yield
    finally:
        elapsed = time.perf_counter() - started
        timings[name] = timings.get(name, 0.0) + elapsed
        LOGGER.info("TIMING %s %.2fs", name, elapsed)


@dataclass
class SequenceFrame:
    index: int
    included: bool
    path: Path
    width: int
    height: int
    siril_homography: list[float] | None = None


@dataclass
class SequenceInfo:
    path: Path
    name: str
    start_index: int
    fixed_len: int
    reference_index: int | None
    frames: list[SequenceFrame]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run LNC on every included frame in a Siril sequence.")
    parser.add_argument("sequence_dir", type=Path)
    parser.add_argument("sequence_name")
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--siril-path", type=Path, default=None)
    parser.add_argument("--binary", type=Path, default=None, help="Override lnc_group_subs binary path.")
    parser.add_argument("--rebuild", action="store_true", help="Run make before checking the C binary.")
    parser.add_argument("--lnc-threads", type=int, default=8)
    parser.add_argument("--lnc-workers", type=int, default=None)
    parser.add_argument(
        "--reference-index",
        type=int,
        default=None,
        help="Preferred sequence frame to use as the LNC photometric reference.",
    )
    parser.add_argument("--diagnostics", action="store_true")
    parser.add_argument(
        "--photometric-model",
        choices=PHOTOMETRIC_MODELS,
        default="local-linear",
        help="Photometric correction model for group targets.",
    )
    parser.add_argument(
        "--findstar-mode",
        choices=FINDSTAR_MODES,
        default="auto",
        help="Star detection parameters; auto uses Siril defaults for SSA-LNC and legacy LNC tuning otherwise.",
    )
    parser.add_argument(
        "--background-estimator",
        choices=("trimmed-mean", "trimmed-median", "sample-median"),
        default="trimmed-median",
    )
    parser.add_argument("--scale-min", type=float, default=0.5)
    parser.add_argument("--scale-max", type=float, default=2.0)
    parser.add_argument("--grid-spacing", type=int, default=128)
    parser.add_argument("--window-size", type=int, default=256)
    parser.add_argument("--min-samples", type=int, default=2000)
    parser.add_argument("--trim-fraction", type=float, default=0.10)
    parser.add_argument("--smooth-passes", type=int, default=2)
    parser.add_argument("--min-valid-fraction", type=float, default=0.30)
    parser.add_argument("--sample-patch-size", type=int, default=25)
    parser.add_argument("--sample-stride", type=int, default=32)
    parser.add_argument("--min-patches", type=int, default=8)
    parser.add_argument("--sample-min-valid", type=float, default=0.60)
    parser.add_argument("--sample-reject-k", type=float, default=2.5)
    parser.add_argument("--star-scale-match-radius", type=float, default=2.0)
    parser.add_argument("--star-scale-min-stars", type=int, default=20)
    parser.add_argument("--star-scale-min-r2", type=float, default=0.90)
    parser.add_argument("--star-scale-clip-sigma", type=float, default=2.5)
    parser.add_argument("--star-scale-saturation-threshold", type=float, default=65535.0)
    parser.add_argument("--star-scale-workers", type=int, default=DEFAULT_STAR_SCALE_WORKERS)
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Write the group manifest and reports without running the C correction.",
    )
    parser.add_argument("--timeout", type=float, default=600.0)
    return parser.parse_args()


def default_lnc_workers(lnc_threads: int, cpu_count: int | None = None) -> int:
    if lnc_threads <= 0:
        raise ValueError("--lnc-threads must be positive")
    cores = cpu_count or os.cpu_count() or lnc_threads
    return max(1, cores // lnc_threads)


def ensure_binary(binary: Path, *, rebuild: bool) -> Path:
    if rebuild or not binary.exists():
        result = subprocess.run(["make", "-C", str(LNC_DIR)], capture_output=True, text=True)
        if result.stdout:
            LOGGER.debug("make stdout:\n%s", result.stdout.rstrip())
        if result.stderr:
            LOGGER.debug("make stderr:\n%s", result.stderr.rstrip())
        if result.returncode != 0:
            raise RuntimeError(
                f"make -C {LNC_DIR} failed with exit code {result.returncode}\n"
                f"{result.stderr or result.stdout}"
            )
    if not binary.exists():
        raise FileNotFoundError(f"LNC group binary was not built: {binary}")
    return binary


def read_fits_shape(path: Path) -> tuple[int, int]:
    header = fits.getheader(path)
    if int(header.get("NAXIS", 0)) < 2:
        raise ValueError(f"{path} has no 2D image data")
    return int(header["NAXIS1"]), int(header["NAXIS2"])


def sequence_frame_path(sequence_dir: Path, sequence_name: str, fixed_len: int, index: int) -> Path:
    stem = f"{sequence_name}{index:0{fixed_len}d}" if fixed_len > 0 else f"{sequence_name}{index}"
    for suffix in FITS_SUFFIXES:
        path = sequence_dir / f"{stem}{suffix}"
        if path.exists():
            return path
    raise FileNotFoundError(f"Could not locate frame {index} for sequence {sequence_name!r}")


def sequence_file_path(sequence_dir: Path, sequence_name: str) -> Path:
    candidates = [
        sequence_dir / f"{sequence_name}.seq",
        sequence_dir / f"{sequence_name}_.seq",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise FileNotFoundError(
        f"Could not find Siril sequence file for {sequence_name!r}; tried "
        + ", ".join(str(path) for path in candidates)
    )


def parse_sequence_from_files(sequence_dir: Path, sequence_name: str) -> SequenceInfo:
    pattern = re.compile(rf"^{re.escape(sequence_name)}_?(\d+)$")
    indexed_paths: list[tuple[int, Path, str]] = []
    for path in sorted(sequence_dir.iterdir()):
        if path.suffix.lower() not in FITS_SUFFIXES:
            continue
        match = pattern.match(path.stem)
        if match is None:
            continue
        digits = match.group(1)
        indexed_paths.append((int(digits), path, path.stem[: -len(digits)]))
    if not indexed_paths:
        raise FileNotFoundError(f"Could not locate FITS frames for sequence {sequence_name!r} in {sequence_dir}")

    fixed_len = max(len(path.stem) - len(prefix) for _, path, prefix in indexed_paths)
    frames = []
    for index, path, _ in indexed_paths:
        width, height = read_fits_shape(path)
        frames.append(
            SequenceFrame(
                index=index,
                included=True,
                path=path,
                width=width,
                height=height,
            )
        )
    return SequenceInfo(
        path=sequence_dir / f"{sequence_name}.seq",
        name=sequence_name,
        start_index=min(index for index, _, _ in indexed_paths),
        fixed_len=fixed_len,
        reference_index=None,
        frames=frames,
    )


def parse_sequence(sequence_dir: Path, sequence_name: str) -> SequenceInfo:
    try:
        seq_path = sequence_file_path(sequence_dir, sequence_name)
    except FileNotFoundError:
        return parse_sequence_from_files(sequence_dir, sequence_name)
    text = seq_path.read_text(encoding="utf-8", errors="replace")
    start_index = 1
    fixed_len = 0
    reference_index: int | None = None
    included_by_index: dict[int, bool] = {}
    matrices: list[list[float]] = []

    parsed_name = sequence_name
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "S" and len(parts) >= 8:
            parsed_name = parts[1].strip("'\"")
            start_index = int(parts[2])
            fixed_len = int(parts[5])
            reference_index = int(parts[6]) if int(parts[6]) > 0 else None
        elif parts[0] == "I" and len(parts) >= 3:
            included_by_index[int(parts[1])] = bool(int(parts[2]))
        elif parts[0].startswith("R"):
            try:
                h_index = parts.index("H")
            except ValueError:
                continue
            values = [float(value) for value in parts[h_index + 1 : h_index + 10]]
            if len(values) == 9:
                matrices.append(values)

    if not included_by_index:
        raise ValueError(f"Sequence file contains no image rows: {seq_path}")

    frames: list[SequenceFrame] = []
    for position, index in enumerate(sorted(included_by_index)):
        path = sequence_frame_path(sequence_dir, parsed_name, fixed_len, index)
        width, height = read_fits_shape(path)
        matrix = matrices[position] if position < len(matrices) else None
        frames.append(
            SequenceFrame(
                index=index,
                included=included_by_index[index],
                path=path,
                width=width,
                height=height,
                siril_homography=matrix,
            )
        )

    return SequenceInfo(
        path=seq_path,
        name=parsed_name,
        start_index=start_index,
        fixed_len=fixed_len,
        reference_index=reference_index,
        frames=frames,
    )


def choose_reference(sequence: SequenceInfo, preferred_index: int | None = None) -> tuple[int, str]:
    included = [frame for frame in sequence.frames if frame.included]
    if not included:
        raise ValueError("Sequence has no included frames")
    if preferred_index is not None and any(frame.index == preferred_index for frame in included):
        return preferred_index, "preferred_reference"
    if sequence.reference_index is not None and any(frame.index == sequence.reference_index for frame in included):
        return sequence.reference_index, "sequence_reference"
    return included[0].index, "first_included_fallback"


def has_usable_homography(frame: SequenceFrame) -> bool:
    if frame.siril_homography is None:
        return False
    matrix = np.array(frame.siril_homography, dtype=np.float64).reshape(3, 3)
    return bool(np.isfinite(matrix).all() and abs(np.linalg.det(matrix)) >= 1e-12)


def choose_lnc_reference(sequence: SequenceInfo, preferred_index: int) -> tuple[int, str]:
    included = [frame for frame in sequence.frames if frame.included]
    preferred = next((frame for frame in included if frame.index == preferred_index), None)
    if preferred is not None and has_usable_homography(preferred):
        return preferred.index, "preferred_reference"
    fallback = next((frame for frame in included if has_usable_homography(frame)), None)
    if fallback is None:
        raise ValueError("No included frame produced a usable registration homography")
    return fallback.index, "usable_homography_fallback"


def run_registration(sequence: SequenceInfo, reference_index: int, siril_path: str, timeout: float) -> None:
    script = f"requires 1.3.5\nregister {sequence.name} -2pass\n"
    run_siril(siril_path, sequence.path.parent, script, context=f"register {sequence.name}", timeout=timeout)


def flip_y_matrix(height: int) -> np.ndarray:
    return np.array([[1.0, 0.0, 0.0], [0.0, -1.0, float(height - 1)], [0.0, 0.0, 1.0]])


def target_to_reference_homography(sequence: SequenceInfo, reference: SequenceFrame, target: SequenceFrame) -> list[float]:
    if reference.siril_homography is None or target.siril_homography is None:
        raise ValueError(f"Missing registration matrix for sequence index {target.index}")
    ref_matrix = np.array(reference.siril_homography, dtype=np.float64).reshape(3, 3)
    target_matrix = np.array(target.siril_homography, dtype=np.float64).reshape(3, 3)
    siril_h = np.linalg.inv(ref_matrix) @ target_matrix
    array_h = flip_y_matrix(reference.height) @ siril_h @ flip_y_matrix(target.height)
    if not np.isfinite(array_h).all():
        raise ValueError(f"Non-finite homography for sequence index {target.index}")
    return [float(value) for value in array_h.reshape(9)]


def target_to_reference_siril_homography(reference: SequenceFrame, target: SequenceFrame) -> np.ndarray:
    if reference.siril_homography is None or target.siril_homography is None:
        raise ValueError(f"Missing registration matrix for sequence index {target.index}")
    ref_matrix = np.array(reference.siril_homography, dtype=np.float64).reshape(3, 3)
    target_matrix = np.array(target.siril_homography, dtype=np.float64).reshape(3, 3)
    siril_h = np.linalg.inv(ref_matrix) @ target_matrix
    if not np.isfinite(siril_h).all():
        raise ValueError(f"Non-finite Siril homography for sequence index {target.index}")
    return siril_h


def lnc_params(args: argparse.Namespace) -> dict[str, Any]:
    params: dict[str, Any] = {
        "background_estimator": args.background_estimator,
        "photometric_model": args.photometric_model,
        "scale_min": args.scale_min,
        "scale_max": args.scale_max,
        "grid_spacing": args.grid_spacing,
        "window_size": args.window_size,
        "min_samples": args.min_samples,
        "trim_fraction": args.trim_fraction,
        "smooth_passes": args.smooth_passes,
        "min_valid_fraction": args.min_valid_fraction,
    }
    if args.background_estimator == "sample-median":
        params.update(
            {
                "sample_patch_size": args.sample_patch_size,
                "sample_stride": args.sample_stride,
                "min_patches": args.min_patches,
                "sample_min_valid": args.sample_min_valid,
                "sample_reject_k": args.sample_reject_k,
            }
        )
    return params


def output_path_for(output_dir: Path, source: Path) -> Path:
    return output_dir / f"lnc_{source.stem}.fits"


def seqfindstar_candidates(sequence: SequenceInfo, frame: SequenceFrame) -> list[Path]:
    work_dir = sequence.path.parent
    widths = [sequence.fixed_len, 5, 4, 0]
    bases = [sequence.name, sequence.name.rstrip("_"), frame.path.stem.rstrip("0123456789")]
    names: list[str] = []
    for base in bases:
        if not base:
            continue
        for width in widths:
            index_text = f"{frame.index:0{width}d}" if width > 0 else str(frame.index)
            names.extend(
                [
                    f"{base}{index_text}.lst",
                    f"{base}_{index_text}.lst",
                ]
            )
    names.append(f"{frame.path.stem}.lst")
    candidates: list[Path] = []
    seen: set[str] = set()
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        candidates.append(work_dir / name)
        candidates.append(work_dir / "cache" / name)
    return candidates


def run_lnc_seqfindstar(
    sequence: SequenceInfo,
    *,
    siril_path: str,
    timeout: float,
    mode: str,
) -> dict[str, Any]:
    if mode == "auto":
        mode = "siril-default"
    if mode not in FINDSTAR_MODES:
        raise ValueError(f"Unknown findstar mode: {mode}")
    command_line = LNC_TUNED_FINDSTAR_COMMAND if mode == "lnc-tuned" else None
    setfindstar_block = f"{command_line}\n" if command_line is not None else ""
    script = f"""requires 1.2.0
{setfindstar_block}seqfindstar {sequence.name}
"""
    result = run_siril(
        siril_path,
        sequence.path.parent,
        script,
        context=f"seqfindstar {sequence.name} ({mode})",
        timeout=timeout,
    )
    report: dict[str, Any] = dict(parse_siril_findstar_report(f"{result.stdout}\n{result.stderr}"))
    report["findstar_mode"] = mode
    report["setfindstar_command"] = command_line
    report["source"] = "seqfindstar"
    return report


def collect_seqfindstar_catalogs(
    sequence: SequenceInfo,
    *,
    star_dir: Path,
    reference_index: int,
) -> tuple[dict[int, list[object]], dict[int, dict[str, Any]], dict[int, str]]:
    catalogs: dict[int, list[object]] = {}
    reports: dict[int, dict[str, Any]] = {}
    missing: dict[int, str] = {}
    frames = [frame for frame in sequence.frames if frame.included and has_usable_homography(frame)]
    for frame in frames:
        source = next((candidate for candidate in seqfindstar_candidates(sequence, frame) if candidate.exists() and candidate.stat().st_size > 0), None)
        if source is None:
            missing[frame.index] = "missing_seqfindstar_list"
            continue
        destination_name = (
            f"stars_{frame.index:05d}_reference.lst"
            if frame.index == reference_index
            else f"stars_{frame.index:05d}.lst"
        )
        destination = star_dir / destination_name
        if source.resolve() != destination.resolve():
            shutil.copy2(source, destination)
        try:
            stars = parse_star_list(destination)
        except Exception as exc:
            missing[frame.index] = f"parse_failed: {type(exc).__name__}: {exc}"
            continue
        catalogs[frame.index] = stars
        reports[frame.index] = {
            "source": "seqfindstar",
            "star_list": str(destination),
            "original_star_list": str(source),
            "stars": len(stars),
        }
    return catalogs, reports, missing


def fallback_findstar_catalog(
    frame: SequenceFrame,
    *,
    star_dir: Path,
    reference_index: int,
    siril_path: str,
    timeout: float,
    mode: str,
) -> tuple[list[object], dict[str, Any]]:
    star_list = (
        star_dir / f"stars_{frame.index:05d}_reference.lst"
        if frame.index == reference_index
        else star_dir / f"stars_{frame.index:05d}.lst"
    )
    report = run_lnc_findstar(
        frame.path,
        star_list,
        siril_path,
        timeout,
        mode=mode,
    )
    report["source"] = "findstar_fallback"
    report["star_list"] = str(star_list)
    return parse_star_list(star_list), report


def estimate_group_star_scales(
    sequence: SequenceInfo,
    *,
    reference_index: int,
    output_dir: Path,
    siril_path: str,
    timeout: float,
    findstar_mode: str,
    options: StarScaleOptions,
    workers: int = DEFAULT_STAR_SCALE_WORKERS,
    siril_semaphore: Any | None = None,
) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]], dict[str, Any]]:
    started = time.perf_counter()
    timings: dict[str, float] = {}
    included = [frame for frame in sequence.frames if frame.included and has_usable_homography(frame)]
    reference = next(frame for frame in included if frame.index == reference_index)
    targets = [frame for frame in included if frame.index != reference_index]
    star_dir = output_dir / "star_scale"
    star_dir.mkdir(parents=True, exist_ok=True)

    if findstar_mode == "auto":
        findstar_mode = "siril-default"

    findstar_reports: dict[str, Any] = {"mode": findstar_mode, "frames": {}, "source": "seqfindstar"}
    catalogs: dict[int, list[object]] = {}
    seq_missing: dict[int, str] = {}
    try:
        with timed_stage(timings, "seqfindstar"):
            with optional_semaphore(siril_semaphore):
                findstar_reports["seqfindstar"] = run_lnc_seqfindstar(
                    sequence,
                    siril_path=siril_path,
                    timeout=timeout,
                    mode=findstar_mode,
                )
        catalogs, seq_reports, seq_missing = collect_seqfindstar_catalogs(
            sequence,
            star_dir=star_dir,
            reference_index=reference_index,
        )
        for index, report in seq_reports.items():
            findstar_reports["frames"][str(index)] = report
    except Exception as exc:
        findstar_reports["seqfindstar"] = {
            "source": "seqfindstar",
            "status": "failed",
            "message": f"{type(exc).__name__}: {exc}",
        }
        seq_missing = {frame.index: "seqfindstar_failed" for frame in included}

    if seq_missing:
        LOGGER.info("Falling back to per-frame findstar for %s frame(s)", len(seq_missing))
    for frame in included:
        if frame.index in catalogs:
            continue
        try:
            with timed_stage(timings, "findstar_fallback"):
                with optional_semaphore(siril_semaphore):
                    stars, report = fallback_findstar_catalog(
                        frame,
                        star_dir=star_dir,
                        reference_index=reference_index,
                        siril_path=siril_path,
                        timeout=timeout,
                        mode=findstar_mode,
                    )
            catalogs[frame.index] = stars
            report["fallback_reason"] = seq_missing.get(frame.index)
            findstar_reports["frames"][str(frame.index)] = report
        except Exception as exc:
            findstar_reports["frames"][str(frame.index)] = {
                "source": "findstar_fallback",
                "status": "failed",
                "message": f"{type(exc).__name__}: {exc}",
                "fallback_reason": seq_missing.get(frame.index),
            }

    reference_stars = catalogs.get(reference.index)
    if reference_stars is None:
        raise RuntimeError(f"Could not build reference star catalog for sequence index {reference.index}")

    scale_reports: dict[int, dict[str, Any]] = {}
    failures: dict[int, dict[str, Any]] = {}

    jobs: list[dict[str, Any]] = []
    for target in targets:
        target_stars = catalogs.get(target.index)
        if target_stars is None:
            failures[target.index] = {
                "sequence_index": target.index,
                "status": "star_scale_exception",
                "message": "missing target star catalog",
            }
            continue
        jobs.append(
            {
                "sequence_index": target.index,
                "target_fits": str(target.path),
                "target_stars": target_stars,
                "target_to_reference_h": target_to_reference_siril_homography(reference, target),
            }
        )

    worker_count = max(1, min(int(workers), len(jobs) or 1))
    LOGGER.info("Estimating star scales with %s process worker(s)", worker_count)
    results: list[tuple[int, dict[str, Any] | None, dict[str, Any] | None]] = []
    if jobs:
        with timed_stage(timings, "star_scale_fit"):
            with ProcessPoolExecutor(
                max_workers=worker_count,
                mp_context=STAR_SCALE_MP_CONTEXT,
                initializer=initialize_star_scale_worker,
                initargs=(str(reference.path), reference_stars, options),
            ) as pool:
                future_to_index = {
                    pool.submit(estimate_star_scale_worker, job): int(job["sequence_index"])
                    for job in jobs
                }
                for future in as_completed(future_to_index):
                    target_index = future_to_index[future]
                    try:
                        result_index, report = future.result()
                        report["sequence_index"] = result_index
                        report["reference_sequence_index"] = reference.index
                        if report.get("ok"):
                            results.append((result_index, report, None))
                        else:
                            results.append(
                                (
                                    result_index,
                                    None,
                                    {
                                        "sequence_index": result_index,
                                        "status": "star_scale_failed",
                                        "message": report.get("message") or "star-scale estimation failed",
                                        "star_scale_report": report,
                                    },
                                )
                            )
                    except Exception as exc:
                        results.append(
                            (
                                target_index,
                                None,
                                {
                                    "sequence_index": target_index,
                                    "status": "star_scale_exception",
                                    "message": f"{type(exc).__name__}: {exc}",
                                },
                            )
                        )

    for target_index, scale_report, failure in results:
        if scale_report is not None:
            scale_reports[target_index] = scale_report
        if failure is not None:
            failures[target_index] = failure
    timings["total"] = time.perf_counter() - started
    findstar_reports["timings"] = timings
    findstar_reports["catalog_count"] = len(catalogs)
    return scale_reports, failures, findstar_reports


def build_manifest(
    sequence: SequenceInfo,
    *,
    reference_index: int,
    reference_source: str,
    output_dir: Path,
    params: dict[str, Any],
    target_star_scales: dict[int, dict[str, Any]] | None = None,
    star_scale_failures: dict[int, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[int]]:
    target_star_scales = target_star_scales or {}
    star_scale_failures = star_scale_failures or {}
    photometric_model = str(params.get("photometric_model") or "local-linear")
    included = [frame for frame in sequence.frames if frame.included and has_usable_homography(frame)]
    skipped = [
        frame.index
        for frame in sequence.frames
        if not frame.included or not has_usable_homography(frame)
    ]
    skipped.extend(sorted(star_scale_failures))
    reference = next(frame for frame in included if frame.index == reference_index)
    targets = []
    for frame in included:
        if frame.index == reference_index:
            continue
        if frame.index in star_scale_failures:
            continue
        target_entry = {
            "sequence_index": frame.index,
            "work_sequence_file": str(frame.path),
            "corrected_sequence_file": str(output_path_for(output_dir, frame.path)),
            "target_to_reference_homography": target_to_reference_homography(sequence, reference, frame),
            "siril_homography": frame.siril_homography,
        }
        if photometric_model == "star-scale-additive":
            scale_report = target_star_scales.get(frame.index)
            if not scale_report or not scale_report.get("ok"):
                skipped.append(frame.index)
                continue
            target_entry.update(
                {
                    "global_scale": scale_report["target_to_reference_scale"],
                    "global_scale_source": "matched-star-flux",
                    "star_scale_diagnostics": scale_report,
                }
            )
        targets.append(
            target_entry
        )

    summary_path = output_dir / "lnc_group_summary.json"
    manifest = {
        "sequence_name": sequence.name,
        "params": params,
        "reference": {
            "sequence_index": reference.index,
            "work_sequence_file": str(reference.path),
            "corrected_sequence_file": str(output_path_for(output_dir, reference.path)),
            "target_to_reference_homography": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
            "siril_homography": reference.siril_homography,
            "reference_source": reference_source,
        },
        "targets": targets,
        "star_scale_failures": [star_scale_failures[index] for index in sorted(star_scale_failures)],
        "output_summary": str(summary_path),
    }
    return manifest, sorted(set(skipped))


def validate_lnc_science_headers(manifest: dict[str, Any]) -> dict[str, Any]:
    checked = 0
    missing_exposure: list[str] = []
    missing_mode: list[str] = []
    entries = [manifest.get("reference", {})]
    entries.extend(manifest.get("targets", []))
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        output = entry.get("corrected_sequence_file")
        if not output:
            continue
        path = Path(str(output))
        header = fits.getheader(path)
        checked += 1
        if not any(key in header for key in ("LIVETIME", "EXPTIME", "EXPOSURE")):
            missing_exposure.append(str(path))
        if "LNCMODE" not in header:
            missing_mode.append(str(path))
    if missing_exposure:
        raise RuntimeError(
            "LNC output missing exposure metadata; refusing to cache/stack header-stripped FITS. "
            f"First missing: {missing_exposure[0]} ({len(missing_exposure)} total)"
        )
    if missing_mode:
        raise RuntimeError(
            "LNC output missing LNCMODE provenance. "
            f"First missing: {missing_mode[0]} ({len(missing_mode)} total)"
        )
    return {
        "checked_count": checked,
        "required_exposure_keys": ["LIVETIME", "EXPTIME", "EXPOSURE"],
        "required_lnc_keys": ["LNCMODE"],
    }


def run_group_sequence_lnc(
    sequence_dir: Path,
    sequence_name: str,
    *,
    output_dir: Path | None = None,
    siril_path: Path | None = None,
    binary: Path | None = None,
    rebuild: bool = False,
    lnc_threads: int = 8,
    lnc_workers: int | None = None,
    reference_index: int | None = None,
    diagnostics: bool = False,
    photometric_model: str = "local-linear",
    findstar_mode: str = "auto",
    background_estimator: str = "trimmed-median",
    scale_min: float = 0.5,
    scale_max: float = 2.0,
    grid_spacing: int = 128,
    window_size: int = 256,
    min_samples: int = 2000,
    trim_fraction: float = 0.10,
    smooth_passes: int = 2,
    min_valid_fraction: float = 0.30,
    sample_patch_size: int = 25,
    sample_stride: int = 32,
    min_patches: int = 8,
    sample_min_valid: float = 0.60,
    sample_reject_k: float = 2.5,
    star_scale_match_radius: float = 2.0,
    star_scale_min_stars: int = 20,
    star_scale_min_r2: float = 0.90,
    star_scale_clip_sigma: float = 2.5,
    star_scale_saturation_threshold: float | None = 65535.0,
    star_scale_workers: int = DEFAULT_STAR_SCALE_WORKERS,
    siril_semaphore: Any | None = None,
    run_correction: bool = True,
    timeout: float = 600.0,
) -> dict[str, Any]:
    started = time.perf_counter()
    stage_timings: dict[str, float] = {}
    if background_estimator not in {"trimmed-mean", "trimmed-median", "sample-median"}:
        raise ValueError(f"Unsupported background estimator: {background_estimator}")
    if photometric_model not in PHOTOMETRIC_MODELS:
        raise ValueError(f"Unsupported photometric model: {photometric_model}")
    lnc_workers = lnc_workers or default_lnc_workers(lnc_threads)
    sequence_dir = sequence_dir.expanduser().resolve()
    output_dir = (output_dir or sequence_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    binary = (binary or LNC_GROUP_BINARY).expanduser().resolve()
    if run_correction:
        binary = ensure_binary(binary, rebuild=rebuild)
    resolved_siril_path = find_siril_path(siril_path)

    LOGGER.info("Siril binary: %s", resolved_siril_path)
    LOGGER.info("Sequence directory: %s", sequence_dir)
    LOGGER.info("Sequence name: %s", sequence_name)
    LOGGER.info("Output directory: %s", output_dir)
    LOGGER.info("LNC group binary: %s", binary)
    LOGGER.info("LNC threads: %s", lnc_threads)
    LOGGER.info("LNC workers: %s", lnc_workers)
    LOGGER.info("Background estimator: %s", background_estimator)
    LOGGER.info("Photometric model: %s", photometric_model)

    LOGGER.info("Parsing sequence")
    with timed_stage(stage_timings, "parse_initial_sequence"):
        initial_sequence = parse_sequence(sequence_dir, sequence_name)
    LOGGER.info("Number of frames: %s", len(initial_sequence.frames))

    LOGGER.info("Choosing reference")
    preferred_reference_index, reference_source = choose_reference(initial_sequence, reference_index)
    LOGGER.info("Reference index: %s", preferred_reference_index)
    LOGGER.info("Reference source: %s", reference_source)

    LOGGER.info("Running registration")
    with timed_stage(stage_timings, "registration"):
        with optional_semaphore(siril_semaphore):
            run_registration(initial_sequence, preferred_reference_index, resolved_siril_path, timeout)
    with timed_stage(stage_timings, "parse_registered_sequence"):
        sequence = parse_sequence(sequence_dir, sequence_name)
    reference_index, reference_source = choose_lnc_reference(sequence, preferred_reference_index)
    LOGGER.info("LNC reference index: %s", reference_index)
    LOGGER.info("LNC reference source: %s", reference_source)
    params_args = argparse.Namespace(
        background_estimator=background_estimator,
        scale_min=scale_min,
        scale_max=scale_max,
        grid_spacing=grid_spacing,
        window_size=window_size,
        min_samples=min_samples,
        trim_fraction=trim_fraction,
        smooth_passes=smooth_passes,
        min_valid_fraction=min_valid_fraction,
        sample_patch_size=sample_patch_size,
        sample_stride=sample_stride,
        min_patches=min_patches,
        sample_min_valid=sample_min_valid,
        sample_reject_k=sample_reject_k,
        photometric_model=photometric_model,
    )
    star_scale_reports: dict[int, dict[str, Any]] = {}
    star_scale_failures: dict[int, dict[str, Any]] = {}
    findstar_reports: dict[str, Any] = {}
    if photometric_model == "star-scale-additive":
        threshold = star_scale_saturation_threshold
        if threshold is not None and threshold < 0:
            threshold = None
        star_scale_options = StarScaleOptions(
            match_radius=star_scale_match_radius,
            saturation_threshold=threshold,
            clip_sigma=star_scale_clip_sigma,
            min_fit_stars=star_scale_min_stars,
            min_r_squared=star_scale_min_r2,
        )
        LOGGER.info("Estimating matched-star scales for group targets")
        with timed_stage(stage_timings, "star_scale"):
            star_scale_reports, star_scale_failures, findstar_reports = estimate_group_star_scales(
                sequence,
                reference_index=reference_index,
                output_dir=output_dir,
                siril_path=resolved_siril_path,
                timeout=timeout,
                findstar_mode=findstar_mode,
                options=star_scale_options,
                workers=star_scale_workers,
                siril_semaphore=siril_semaphore,
            )
        LOGGER.info(
            "Star-scale target support: %s success, %s failed",
            len(star_scale_reports),
            len(star_scale_failures),
        )
    with timed_stage(stage_timings, "build_manifest"):
        manifest, skipped = build_manifest(
            sequence,
            reference_index=reference_index,
            reference_source=reference_source,
            output_dir=output_dir,
            params=lnc_params(params_args),
            target_star_scales=star_scale_reports,
            star_scale_failures=star_scale_failures,
        )

    manifest_path = output_dir / "lnc_group_manifest.json"
    with timed_stage(stage_timings, "write_manifest"):
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if run_correction:
        LOGGER.info("Running LNC group")
        env = os.environ.copy()
        env["LNC_WRITE_DIAGNOSTICS"] = "1" if diagnostics else "0"
        with timed_stage(stage_timings, "c_group_correction"):
            correction = subprocess.run(
                [
                    str(binary),
                    "--lnc-threads",
                    str(lnc_threads),
                    "--lnc-workers",
                    str(lnc_workers),
                    str(manifest_path),
                ],
                capture_output=True,
                text=True,
                env=env,
            )
            if correction.stdout:
                LOGGER.debug("lnc_group_subs stdout:\n%s", correction.stdout.rstrip())
            if correction.stderr:
                LOGGER.debug("lnc_group_subs stderr:\n%s", correction.stderr.rstrip())
            if correction.returncode != 0:
                raise RuntimeError(
                    f"lnc_group_subs failed with exit code {correction.returncode}\n"
                    f"stdout:\n{correction.stdout[-4000:]}\nstderr:\n{correction.stderr[-4000:]}"
                )

        with timed_stage(stage_timings, "header_validation"):
            header_validation = validate_lnc_science_headers(manifest)
    else:
        LOGGER.info("Prepared LNC group manifest without running correction")
        header_validation = {"checked_count": 0, "deferred": True}

    LOGGER.info("Writing wrapper summary")
    wrapper_summary = {
        "sequence_dir": str(sequence_dir),
        "sequence_name": sequence.name,
        "reference_index": reference_index,
        "reference_source": reference_source,
        "skipped_sequence_indices": skipped,
        "manifest_path": str(manifest_path),
        "c_summary_path": manifest.get("output_summary"),
        "lnc_threads": lnc_threads,
        "lnc_workers": lnc_workers,
        "output_format": "float32-raw",
        "photometric_model": photometric_model,
        "star_scale_reports": star_scale_reports,
        "star_scale_failures": star_scale_failures,
        "findstar_reports": findstar_reports,
        "star_scale_workers": star_scale_workers,
        "header_validation": header_validation,
        "correction_deferred": not run_correction,
        "stage_timings": stage_timings,
        "elapsed_seconds": time.perf_counter() - started,
    }
    (output_dir / "lnc_group_sequence_report.json").write_text(
        json.dumps(wrapper_summary, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    LOGGER.info("Done")
    return wrapper_summary


def main() -> int:
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    args = parse_args()
    run_group_sequence_lnc(
        args.sequence_dir,
        args.sequence_name,
        output_dir=args.output_dir,
        siril_path=args.siril_path,
        binary=args.binary,
        rebuild=args.rebuild,
        lnc_threads=args.lnc_threads,
        lnc_workers=args.lnc_workers,
        reference_index=args.reference_index,
        diagnostics=args.diagnostics,
        photometric_model=args.photometric_model,
        findstar_mode=args.findstar_mode,
        background_estimator=args.background_estimator,
        scale_min=args.scale_min,
        scale_max=args.scale_max,
        grid_spacing=args.grid_spacing,
        window_size=args.window_size,
        min_samples=args.min_samples,
        trim_fraction=args.trim_fraction,
        smooth_passes=args.smooth_passes,
        min_valid_fraction=args.min_valid_fraction,
        sample_patch_size=args.sample_patch_size,
        sample_stride=args.sample_stride,
        min_patches=args.min_patches,
        sample_min_valid=args.sample_min_valid,
        sample_reject_k=args.sample_reject_k,
        star_scale_match_radius=args.star_scale_match_radius,
        star_scale_min_stars=args.star_scale_min_stars,
        star_scale_min_r2=args.star_scale_min_r2,
        star_scale_clip_sigma=args.star_scale_clip_sigma,
        star_scale_saturation_threshold=args.star_scale_saturation_threshold,
        star_scale_workers=args.star_scale_workers,
        run_correction=not args.prepare_only,
        timeout=args.timeout,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
