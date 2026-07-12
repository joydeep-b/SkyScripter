#!/usr/bin/env python3
"""Run (only when requested) the eight real plate-solved SSA-LNC test pairs.

The default is a preflight/dry run.  Pass ``--run`` to execute the expensive
matrix after the order-five plate-solved inputs have been reviewed.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.image as mpimg
import matplotlib.pyplot as plt
import numpy as np
from astropy.io import fits


DEFAULT_ROOT = Path("/scratch/joydeepb/astro_temp/markarians/platesolved_lnc_testing")
INPUT_NAMES = (
    "MARKCHAIN_FRITZ__default__master_H.fit",
    "bray__Ha_RASA1__master_H.fit",
    "Andrew_Warner__default__master_H.fit",
    "Cedric-Charles__default__master_H.fit",
    "joydeepb__calibrated_subs__master_H.fit",
)
REFERENCE_NAMES = INPUT_NAMES[:2]
SCRIPT = Path(__file__).with_name("lnc_platesolved_ssa_pair.py")


def stem(path: Path) -> str:
    return path.stem.replace(" ", "_")


def pair_specs(inputs: dict[str, Path]) -> list[tuple[Path, Path]]:
    return [(inputs[reference], inputs[target]) for reference in REFERENCE_NAMES for target in INPUT_NAMES if target != reference]


def validate_input(path: Path) -> dict[str, object]:
    """Fail closed unless a supplied native image has usable order-five SIP."""
    if not path.is_file():
        return {"ok": False, "path": str(path), "reason": "missing_input"}
    try:
        with fits.open(path, memmap=False) as hdul:
            data = hdul[0].data
            header = hdul[0].header
        if data is None or data.ndim != 2:
            return {"ok": False, "path": str(path), "reason": "not_2d_fits"}
        if int(header.get("A_ORDER", -1)) != 5 or int(header.get("B_ORDER", -1)) != 5:
            return {"ok": False, "path": str(path), "reason": "missing_order5_forward_sip"}
        from lnc_platesolved_pair import read_celestial_wcs

        info = read_celestial_wcs(path)
        x = np.array([0.0, info.width - 1.0, (info.width - 1.0) / 2.0])
        y = np.array([0.0, info.height - 1.0, (info.height - 1.0) / 2.0])
        world = info.wcs.all_pix2world(x, y, 0)
        rx, ry = info.wcs.all_world2pix(*world, 0)
        error = float(np.max(np.hypot(rx - x, ry - y)))
        if not np.isfinite(error) or error > 0.05:
            return {"ok": False, "path": str(path), "reason": "round_trip_error", "round_trip_max_px": error}
        return {
            "ok": True,
            "path": str(path),
            "dimensions": [info.width, info.height],
            "pixel_scale_arcsec": info.pixel_scale_arcsec,
            "round_trip_max_px": error,
        }
    except Exception as exc:
        return {"ok": False, "path": str(path), "reason": f"invalid_wcs: {exc}"}


def value(report: dict[str, object], *keys: str) -> object | None:
    current: object = report
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def pair_row(reference: Path, target: Path, pair_dir: Path, status: str, error: str | None = None) -> dict[str, object]:
    report_path = pair_dir / "diagnostics" / "platesolved_ssa_report.json"
    report = json.loads(report_path.read_text()) if report_path.exists() else {}
    return {
        "reference": reference.name,
        "target": target.name,
        "pair_directory": str(pair_dir),
        "status": status,
        "error": error,
        "global_scale_g": value(report, "star_scale", "target_to_reference_scale"),
        "matched_stars": value(report, "star_scale", "matched_stars"),
        "used_stars": value(report, "star_scale", "used_stars"),
        "star_r_squared": value(report, "star_scale", "robust_fit", "r_squared"),
        "mapping_rms_px": value(report, "wcs_mapping", "mapping", "interpolation_rms_reference_pixels"),
        "mapping_max_px": value(report, "wcs_mapping", "mapping", "interpolation_max_reference_pixels"),
        "overlap_fraction": value(report, "wcs_mapping", "mapping", "node_coverage_fraction"),
        "reference_valid_fraction": value(report, "core_report", "reference_grid", "valid_fraction"),
        "target_valid_fraction": value(report, "core_report", "target_grid", "valid_fraction"),
        "mapped_fraction": value(report, "core_report", "mapping", "mapped_fraction"),
        "pre_correction_rms": value(report, "background_metrics", "pre_correction_rms"),
        "independent_corrected_background_rms": value(report, "background_metrics", "independent_corrected_background_rms"),
        "offset_construction_closure_rms": value(report, "background_metrics", "offset_construction_closure_rms"),
        "wrapper_total_seconds": value(report, "timings_seconds", "total"),
        "core_seconds": value(report, "core_report", "timing_seconds"),
    }


def write_table(root: Path, rows: list[dict[str, object]]) -> None:
    fields = list(rows[0]) if rows else ["reference", "target", "status", "error"]
    with (root / "test_matrix.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    (root / "test_matrix.json").write_text(json.dumps(rows, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def montage(root: Path, rows: list[dict[str, object]], filename: str, relative: str, *, fits_preview: bool = False) -> None:
    columns = 2
    figure, axes = plt.subplots(max(1, int(np.ceil(len(rows) / columns))), columns, figsize=(12, 4 * max(1, int(np.ceil(len(rows) / columns)))))
    for axis, row in zip(np.ravel(axes), rows, strict=False):
        path = Path(str(row["pair_directory"])) / relative
        axis.set_title(f"{row['reference']} → {row['target']}\n{row['status']}", fontsize=7)
        try:
            if fits_preview:
                with fits.open(path, memmap=True) as hdul:
                    source = hdul[0].data
                    if source is None or source.ndim != 2:
                        raise ValueError("not a 2D FITS image")
                    stride = max(1, math.ceil(math.sqrt(source.size / 360_000)))
                    data = np.array(source[::stride, ::stride], dtype=np.float32, copy=True)
                finite = data[np.isfinite(data)]
                axis.imshow(data, origin="lower", cmap="gray", vmin=np.percentile(finite, 2), vmax=np.percentile(finite, 99.5))
            else:
                axis.imshow(mpimg.imread(path))
            axis.axis("off")
        except Exception:
            axis.text(0.5, 0.5, str(row.get("error") or "artifact unavailable"), ha="center", va="center", wrap=True)
            axis.axis("off")
    for axis in np.ravel(axes)[len(rows):]:
        axis.axis("off")
    figure.tight_layout()
    figure.savefig(root / filename, dpi=150)
    plt.close(figure)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Preflight or run the eight ordered order-5-SIP SSA-LNC real-data pairs.")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="platesolved_lnc_testing root")
    parser.add_argument("--run", action="store_true", help="execute pairs; without this flag only preflight and manifests are written")
    parser.add_argument("--overwrite", action="store_true", help="allow replacing existing pair outputs")
    parser.add_argument("--workers", type=int, default=1, help="bounded concurrent pair wrappers (default: 1)")
    parser.add_argument("--threads", type=int, help="OpenMP threads per pair; defaults to core budget divided by workers")
    parser.add_argument("--core-budget", type=int, default=os.cpu_count() or 1, help="maximum aggregate OpenMP threads across workers")
    parser.add_argument("--timeout", type=float, default=1800, help="per-pair wrapper timeout in seconds")
    parser.add_argument("--background-grid-arcmin", type=float, default=10.0, help="Common angular background grid scale forwarded to every pair")
    parser.add_argument("--background-window-arcmin", type=float, default=20.0, help="Common angular background window scale forwarded to every pair")
    return parser.parse_args(argv)


def resolve_pair_threads(*, workers: int, threads: int | None, core_budget: int) -> int:
    """Resolve a safe per-process OpenMP count within the aggregate CPU budget."""
    if workers < 1 or core_budget < 1:
        raise ValueError("--workers and --core-budget must be positive")
    pair_threads = threads if threads is not None else max(1, core_budget // workers)
    if pair_threads < 1 or pair_threads * workers > core_budget:
        raise ValueError("workers × threads must not exceed --core-budget")
    return pair_threads


def run_pair(
    reference: Path,
    target: Path,
    pair_dir: Path,
    *,
    script: Path,
    timeout: float,
    threads: int,
    background_grid_arcmin: float,
    background_window_arcmin: float,
) -> tuple[int, str | None]:
    """Run one isolated pair; all writes remain under its deterministic directory."""
    output = pair_dir / "corrected_target.fit"
    if pair_dir.exists():
        shutil.rmtree(pair_dir)
    pair_dir.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable, str(script), str(reference), str(target), str(output),
        "--assume-solved", "--diag-dir", str(pair_dir / "diagnostics"),
        "--timeout", str(timeout), "--background-grid-arcmin", str(background_grid_arcmin),
        "--background-window-arcmin", str(background_window_arcmin), "--threads", str(threads),
    ]
    (pair_dir / "command.json").write_text(json.dumps(command, indent=2) + "\n", encoding="utf-8")
    try:
        completed = subprocess.run(command, text=True, capture_output=True, timeout=timeout)
        (pair_dir / "stdout.log").write_text(completed.stdout, encoding="utf-8")
        (pair_dir / "stderr.log").write_text(completed.stderr, encoding="utf-8")
        if completed.returncode == 0:
            return 0, None
        detail = completed.stderr.strip().splitlines()
        message = detail[-1] if detail else f"exit {completed.returncode}"
        if "WCS/SIP mapping mesh did not satisfy overlap/error gates" in completed.stderr:
            return completed.returncode, f"quality_gate_rejected: {message}"
        return completed.returncode, message
    except subprocess.TimeoutExpired as exc:
        (pair_dir / "stdout.log").write_text(exc.stdout or "", encoding="utf-8")
        (pair_dir / "stderr.log").write_text(exc.stderr or "", encoding="utf-8")
        return 1, f"timeout after {timeout:.0f}s"
    except OSError as exc:
        return 1, f"launch failed: {exc}"


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.root.expanduser().resolve()
    inputs = {name: root / "platesolved_inputs" / name for name in INPUT_NAMES}
    validation = {name: validate_input(path) for name, path in inputs.items()}
    pairs = pair_specs(inputs)
    root.mkdir(parents=True, exist_ok=True)
    pair_threads = resolve_pair_threads(workers=args.workers, threads=args.threads, core_budget=args.core_budget)
    rows_by_pair: dict[tuple[Path, Path], dict[str, object]] = {}
    scheduled: list[tuple[Path, Path, Path]] = []
    for reference, target in pairs:
        pair_dir = root / "pairs" / f"{stem(reference)}__to__{stem(target)}"
        output = pair_dir / "corrected_target.fit"
        valid = validation[reference.name]["ok"] and validation[target.name]["ok"]
        if not valid:
            rows_by_pair[(reference, target)] = pair_row(reference, target, pair_dir, "preflight_failed", json.dumps({"reference": validation[reference.name], "target": validation[target.name]}))
            continue
        if not args.run:
            rows_by_pair[(reference, target)] = pair_row(reference, target, pair_dir, "ready")
            continue
        if output.exists() and not args.overwrite:
            rows_by_pair[(reference, target)] = pair_row(reference, target, pair_dir, "skipped_existing", "pass --overwrite to replace")
            continue
        scheduled.append((reference, target, pair_dir))
    if args.run and scheduled:
        with ThreadPoolExecutor(max_workers=min(args.workers, len(scheduled))) as pool:
            futures = [
                pool.submit(
                    run_pair, reference, target, pair_dir, script=SCRIPT, timeout=args.timeout,
                    threads=pair_threads, background_grid_arcmin=args.background_grid_arcmin,
                    background_window_arcmin=args.background_window_arcmin,
                )
                for reference, target, pair_dir in scheduled
            ]
            # Consume in pair-spec order: reports remain deterministic even when
            # execution completion order differs.
            for (reference, target, pair_dir), future in zip(scheduled, futures, strict=True):
                try:
                    returncode, error = future.result()
                except Exception as exc:
                    returncode, error = 1, f"worker exception: {type(exc).__name__}: {exc}"
                if returncode == 0:
                    status = "succeeded"
                elif error and error.startswith("quality_gate_rejected:"):
                    status = "quality_gate_rejected"
                else:
                    status = "failed"
                rows_by_pair[(reference, target)] = pair_row(reference, target, pair_dir, status, error)
    rows = [rows_by_pair[(reference, target)] for reference, target in pairs]
    write_table(root, rows)
    for obsolete in (
        "background_components_montage.jpg",
        "background_components_montage.png",
        "corrected_previews_montage.png",
    ):
        (root / obsolete).unlink(missing_ok=True)
    montage(root, rows, "flux_scatter_montage.png", "diagnostics/flux_scatter.png")
    montage(
        root,
        rows,
        "reference_background_in_target_geometry_montage.jpg",
        "diagnostics/reference_background_in_target_geometry.jpg",
    )
    montage(
        root,
        rows,
        "target_background_scaled_montage.jpg",
        "diagnostics/target_background_scaled.jpg",
    )
    montage(root, rows, "offset_map_montage.jpg", "diagnostics/offset_map.jpg")
    montage(
        root,
        rows,
        "reference_stars_on_target_montage.jpg",
        "diagnostics/reference_stars_on_target.jpg",
    )
    summary = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "execution_requested": args.run,
        "execution_controls": {"workers": args.workers, "threads_per_pair": pair_threads, "core_budget": args.core_budget},
        "input_validation": validation,
        "successful": [row for row in rows if row["status"] == "succeeded"],
        "failed_or_rejected": [row for row in rows if row["status"] not in ("succeeded", "ready", "skipped_existing")],
        "rows": rows,
    }
    (root / "test_summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0 if all(row["status"] in ("succeeded", "ready", "skipped_existing") for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
