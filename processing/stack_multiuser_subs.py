#!/usr/bin/env python3

import argparse
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

if __package__ is None or __package__ == "":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from processing.multiuser_lnc_common import (
    add_verbosity_args,
    configure_logging,
    find_siril_path,
    log_done,
    log_running,
    log_step,
    log_summary,
    render_progress,
    run_siril_script,
    summarize_exception,
    verbosity_from_args,
    write_failure_log,
)

LOGGER = logging.getLogger("multiuser_stack")

DEFAULT_REPORT = Path("/scratch/joydeepb/astro_temp/M_40/.moonless_subs/filter_lookup_report.json")
DEFAULT_SCRIPT_DIR = Path(__file__).resolve().parent / "subprocess_scripts"
DEFAULT_STACK_SCRIPT = DEFAULT_SCRIPT_DIR / "stack.ssf"
DEFAULT_BKG_STACK_SCRIPT = DEFAULT_SCRIPT_DIR / "bkg_stack.ssf"
VALID_FILTERS = {"L", "R", "G", "B", "H", "S", "O"}
FILTER_ORDER = {"L": 0, "R": 1, "G": 2, "B": 3, "H": 4, "S": 5, "O": 6}
FILTER_FOLDER_ALIASES = {
    "L": "L",
    "LUM": "L",
    "LUMINANCE": "L",
    "R": "R",
    "RED": "R",
    "G": "G",
    "GREEN": "G",
    "B": "B",
    "BLUE": "B",
    "H": "H",
    "HA": "H",
    "HALPHA": "H",
    "HYDROGENALPHA": "H",
    "S": "S",
    "SII": "S",
    "S2": "S",
    "SULFURII": "S",
    "SULPHURII": "S",
    "O": "O",
    "OIII": "O",
    "O3": "O",
    "OXYGENIII": "O",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create per-user LRGB master stacks using Siril from a filter lookup report."
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=DEFAULT_REPORT,
        help="Path to filter_lookup_report.json",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=None,
        help="Output root directory. Defaults to <report_dir>/per_user_stacks",
    )
    parser.add_argument(
        "--siril-path",
        type=Path,
        default=None,
        help="Optional explicit path to Siril executable.",
    )
    parser.add_argument(
        "--min-frames",
        type=int,
        default=3,
        help="Minimum number of subs required for a user/filter stack.",
    )
    parser.add_argument(
        "--bkg",
        action="store_true",
        help="Use the background-subtracted Siril stacking script.",
    )
    parser.add_argument(
        "--stack-script",
        type=Path,
        default=DEFAULT_STACK_SCRIPT,
        help="Path to the non-background-subtracted Siril stack script.",
    )
    parser.add_argument(
        "--bkg-stack-script",
        type=Path,
        default=DEFAULT_BKG_STACK_SCRIPT,
        help="Path to the background-subtracted Siril stack script.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned operations without running Siril.",
    )
    parser.add_argument(
        "--group-workers",
        type=int,
        default=1,
        help="Maximum number of groups processed concurrently (default: 1).",
    )
    parser.add_argument(
        "--total-threads",
        type=int,
        default=None,
        help=(
            "Total Siril CPU-thread budget shared across concurrent groups. "
            "Required when --group-workers is greater than 1."
        ),
    )
    add_verbosity_args(parser)
    return parser.parse_args()


def safe_name(value: str) -> str:
    value = value.strip()
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", value)
    value = value.strip("._")
    return value or "unknown"


def threads_per_group(
    total_threads: int,
    group_workers: int,
) -> int:
    return max(1, (total_threads + group_workers - 1) // group_workers)


def configure_siril_threads(script_text: str, thread_count: int) -> str:
    setcpu_pattern = re.compile(r"(?im)^[ \t]*setcpu[ \t]+\d+[ \t]*$")
    replacement = f"setcpu {thread_count}"
    if setcpu_pattern.search(script_text):
        return setcpu_pattern.sub(replacement, script_text, count=1)

    requires_match = re.search(r"(?im)^[ \t]*requires[^\n]*(?:\n|$)", script_text)
    if requires_match:
        return (
            script_text[: requires_match.end()]
            + replacement
            + "\n"
            + script_text[requires_match.end() :]
        )
    return replacement + "\n" + script_text


def canonical_filter_folder(value: str) -> str | None:
    normalized = re.sub(r"[^A-Za-z0-9]+", "", value).upper()
    return FILTER_FOLDER_ALIASES.get(normalized)


def extract_user_and_equipment(
    source_file: Path,
    input_dir: Path,
    filter_name: str,
) -> tuple[str, str]:
    try:
        relative_path = source_file.relative_to(input_dir)
    except ValueError as exc:
        raise ValueError(f"source file is not under input_dir: {source_file}") from exc

    if not relative_path.parts:
        raise ValueError(f"source file has no path relative to input_dir: {source_file}")
    user_name = relative_path.parts[0] or "unknown"

    if len(relative_path.parts) <= 2:
        return user_name, "default"

    top_folder = relative_path.parts[1]
    if len(relative_path.parts) == 3 and canonical_filter_folder(top_folder) == filter_name:
        return user_name, "default"

    return user_name, top_folder


def moon_rejected(row: dict) -> bool:
    """True if the collector marked this report row as not collected due to moon filtering."""
    moon_status = str(row.get("moon_status") or "").strip()
    return moon_status == "filtered_out" or moon_status.startswith("metric_error")


def parse_report(report_path: Path) -> tuple[dict[tuple[str, str, str], list[Path]], dict[str, int]]:
    stats = {
        "total_rows": 0,
        "eligible_rows": 0,
        "skipped_missing_source": 0,
        "skipped_moon_filtered": 0,
        "skipped_outside_input_dir": 0,
    }
    groups: dict[tuple[str, str, str], list[Path]] = {}

    with report_path.open("r", encoding="utf-8") as handle:
        report = json.load(handle)

    if not isinstance(report, dict):
        raise ValueError("Report must be a JSON object.")

    input_dir_text = str(report.get("input_dir") or "").strip()
    if not input_dir_text:
        raise ValueError("Report is missing required field: input_dir")
    input_dir = Path(input_dir_text).expanduser().resolve()

    rows = report.get("rows")
    if not isinstance(rows, list):
        raise ValueError("Report is missing required list field: rows")

    for row in rows:
        stats["total_rows"] += 1
        if not isinstance(row, dict):
            continue

        if moon_rejected(row):
            stats["skipped_moon_filtered"] += 1
            continue

        final_filter = str(row.get("final_filter") or "").strip().upper()
        source_file_text = str(row.get("source_file") or "").strip()

        if final_filter not in VALID_FILTERS:
            LOGGER.debug("skip row: invalid/absent filter %r (%s)", final_filter, source_file_text)
            continue
        if not source_file_text:
            LOGGER.debug("skip row: missing source_file")
            continue

        source_file = Path(source_file_text).expanduser()
        if not source_file.exists():
            stats["skipped_missing_source"] += 1
            LOGGER.debug("skip row: source missing %s", source_file)
            continue

        try:
            user_name, equipment_name = extract_user_and_equipment(
                source_file,
                input_dir,
                final_filter,
            )
        except ValueError:
            stats["skipped_outside_input_dir"] += 1
            LOGGER.debug("skip row: outside input_dir %s", source_file)
            continue
        key = (user_name, equipment_name, final_filter)
        groups.setdefault(key, []).append(source_file)
        stats["eligible_rows"] += 1

    return groups, stats


def find_stack_output(working_dir: Path) -> Path:
    process_dir = working_dir / ".process"
    for ext in (".fit", ".fits"):
        candidate = process_dir / f"stack{ext}"
        if candidate.exists():
            return candidate
    raise FileNotFoundError(
        f"Expected Siril stack output not found in {process_dir}: stack.fit/.fits"
    )


def cleanup_work_dir_after_success(
    working_dir: Path,
    log_path: Path,
    context: str,
) -> None:
    try:
        shutil.rmtree(working_dir)
    except OSError as exc:
        LOGGER.warning("Could not delete work dir for %s at %s: %s", context, working_dir, exc)


def prepare_work_files(
    working_dir: Path,
    source_files: list[Path],
) -> None:
    if working_dir.exists():
        shutil.rmtree(working_dir)
    working_dir.mkdir(parents=True, exist_ok=True)

    for idx, source in enumerate(sorted(source_files), start=1):
        link_path = working_dir / f"pp_light_{idx:05d}{source.suffix.lower()}"
        link_path.symlink_to(source.resolve())


def stack_group(
    *,
    user_name: str,
    equipment_name: str,
    filter_name: str,
    files: list[Path],
    output_root: Path,
    siril_path: str,
    script_text: str,
    log_path: Path,
    dry_run: bool,
) -> Path:
    user_safe = safe_name(user_name)
    equipment_safe = safe_name(equipment_name)
    work_dir = output_root / "work" / user_safe / equipment_safe / filter_name
    masters_dir = output_root / "masters" / user_safe / equipment_safe
    destination = masters_dir / f"master_{filter_name}.fit"

    if dry_run:
        # The caller already emits a "▸ label (N frames)" line; keep the path
        # detail to the run-log file only.
        LOGGER.debug("[DRY-RUN] would write %s", destination)
        return destination

    masters_dir.mkdir(parents=True, exist_ok=True)

    context = f"user={user_name} equipment={equipment_name} filter={filter_name}"
    prepare_work_files(work_dir, files)
    run_siril_script(siril_path, work_dir, script_text, log_path, context)
    produced = find_stack_output(work_dir)

    if destination.exists():
        destination.unlink()
    shutil.move(str(produced), str(destination))
    cleanup_work_dir_after_success(work_dir, log_path, context)
    return destination


def sort_group_key(item: tuple[str, str, str]) -> tuple[str, str, int]:
    user_name, equipment_name, filter_name = item
    return user_name.lower(), equipment_name.lower(), FILTER_ORDER.get(filter_name, 99)


def destination_for_group(
    output_root: Path,
    user_name: str,
    equipment_name: str,
    filter_name: str,
) -> Path:
    user_safe = safe_name(user_name)
    equipment_safe = safe_name(equipment_name)
    return output_root / "masters" / user_safe / equipment_safe / f"master_{filter_name}.fit"


def stack_log_path(
    output_root: Path,
    user_name: str,
    equipment_name: str,
    filter_name: str,
    timestamp: str,
) -> Path:
    user_safe = safe_name(user_name)
    equipment_safe = safe_name(equipment_name)
    return (
        output_root
        / "masters"
        / user_safe
        / equipment_safe
        / f"stack_{user_safe}_{equipment_safe}_{filter_name}_{timestamp}.log"
    )


def rebuild_all_users_index(output_root: Path, dry_run: bool) -> int:
    all_users_root = output_root / "all_users"
    masters_root = output_root / "masters"
    link_count = 0

    filter_names = sorted(VALID_FILTERS, key=lambda filter_name: FILTER_ORDER.get(filter_name, 99))
    for filter_name in filter_names:
        filter_dir = all_users_root / filter_name
        if dry_run:
            LOGGER.debug("[DRY-RUN] ensure directory: %s", filter_dir)
        else:
            filter_dir.mkdir(parents=True, exist_ok=True)

        if filter_dir.exists():
            for existing in filter_dir.iterdir():
                if existing.is_symlink():
                    if dry_run:
                        LOGGER.debug("[DRY-RUN] remove stale link: %s", existing)
                    else:
                        existing.unlink()

        if not masters_root.exists():
            continue

        user_dirs = sorted((p for p in masters_root.iterdir() if p.is_dir()), key=lambda p: p.name.lower())
        for user_dir in user_dirs:
            equipment_dirs = sorted((p for p in user_dir.iterdir() if p.is_dir()), key=lambda p: p.name.lower())
            for equipment_dir in equipment_dirs:
                master_name = f"master_{filter_name}.fit"
                master_path = equipment_dir / master_name
                if not master_path.exists():
                    continue

                link_name = f"{user_dir.name}__{equipment_dir.name}__{master_name}"
                link_path = filter_dir / link_name
                link_target = os.path.relpath(master_path, link_path.parent)
                if dry_run:
                    LOGGER.debug("[DRY-RUN] link %s -> %s", link_path, link_target)
                else:
                    link_path.symlink_to(link_target)
                link_count += 1

    return link_count


def group_label(user_name: str, equipment_name: str, filter_name: str) -> str:
    """Compact, path-free label for the console (keeps lines from wrapping)."""
    return f"{user_name}/{equipment_name}/{filter_name}"


def main() -> None:
    args = parse_args()
    report_path = args.report.expanduser().resolve()
    output_root = (
        args.output_root.expanduser().resolve()
        if args.output_root is not None
        else (report_path.parent / "per_user_stacks").resolve()
    )
    configure_logging(output_root, verbosity=verbosity_from_args(args), logger_name=LOGGER.name)

    if not report_path.exists():
        LOGGER.error("Report file does not exist: %s", report_path)
        sys.exit(1)
    if args.min_frames < 1:
        LOGGER.error("--min-frames must be at least 1")
        sys.exit(1)
    if args.group_workers < 1:
        LOGGER.error("--group-workers must be at least 1")
        sys.exit(1)
    if args.total_threads is not None and args.total_threads < 1:
        LOGGER.error("--total-threads must be at least 1")
        sys.exit(1)
    if args.group_workers > 1 and args.total_threads is None:
        LOGGER.error("--total-threads is required when --group-workers is greater than 1")
        sys.exit(1)

    stack_script_path = (
        args.bkg_stack_script if args.bkg else args.stack_script
    ).expanduser().resolve()
    if not stack_script_path.exists():
        LOGGER.error("Stack script does not exist: %s", stack_script_path)
        sys.exit(1)
    script_text = stack_script_path.read_text(encoding="utf-8")
    siril_threads_per_group = None
    if args.total_threads is not None:
        siril_threads_per_group = threads_per_group(
            args.total_threads,
            args.group_workers,
        )
        script_text = configure_siril_threads(script_text, siril_threads_per_group)

    groups, stats = parse_report(report_path)
    sorted_keys = sorted(groups.keys(), key=sort_group_key)

    # Compact console summary; full paths and thread math go to the run-log file.
    log_step(
        LOGGER,
        f"{report_path.name}: {stats['total_rows']} rows → "
        f"{stats['eligible_rows']} eligible → {len(sorted_keys)} groups",
    )
    if siril_threads_per_group is not None:
        log_step(
            LOGGER,
            f"siril {siril_threads_per_group} threads/group · {args.group_workers} worker(s)",
        )
        LOGGER.debug(
            "Total Siril threads: %s; per group: %s; max allocated: %s",
            args.total_threads,
            siril_threads_per_group,
            siril_threads_per_group * args.group_workers,
        )
    else:
        log_step(
            LOGGER,
            f"siril threads unchanged · {args.group_workers} worker(s)",
        )
    LOGGER.debug("Report: %s", report_path)
    LOGGER.debug("Output root: %s", output_root)
    LOGGER.debug("Stack script: %s", stack_script_path)

    siril_path = None
    if not args.dry_run:
        output_root.mkdir(parents=True, exist_ok=True)
        siril_path = find_siril_path(args.siril_path)
        LOGGER.debug("Siril: %s", siril_path)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    skipped_small_groups = 0
    skipped_existing = 0
    successful_stacks = 0
    all_users_links_created = 0
    failed_jobs: list[dict[str, str]] = []
    pending_jobs: list[tuple[str, str, str, list[Path], Path]] = []

    for user_name, equipment_name, filter_name in sorted_keys:
        files = groups[(user_name, equipment_name, filter_name)]
        label = group_label(user_name, equipment_name, filter_name)
        if len(files) < args.min_frames:
            skipped_small_groups += 1
            log_step(LOGGER, f"skip {label}: {len(files)} frame(s) < min {args.min_frames}")
            continue

        destination = destination_for_group(
            output_root,
            user_name,
            equipment_name,
            filter_name,
        )
        if destination.exists():
            skipped_existing += 1
            LOGGER.debug("skip %s: master exists at %s", label, destination)
            continue

        job_log_path = stack_log_path(
            output_root,
            user_name,
            equipment_name,
            filter_name,
            timestamp,
        )
        pending_jobs.append(
            (user_name, equipment_name, filter_name, files, job_log_path)
        )

    total_jobs = len(pending_jobs)
    completed = 0
    run_started = time.monotonic()
    active_labels: set[str] = set()
    active_lock = threading.Lock()

    def run_pending_group(
        job: tuple[str, str, str, list[Path], Path],
    ) -> Path:
        user_name, equipment_name, filter_name, files, job_log_path = job
        label = group_label(user_name, equipment_name, filter_name)
        with active_lock:
            active_labels.add(label)
        log_running(LOGGER, f"{label} ({len(files)} frames)")
        try:
            return stack_group(
                user_name=user_name,
                equipment_name=equipment_name,
                filter_name=filter_name,
                files=files,
                output_root=output_root,
                siril_path=siril_path or "",
                script_text=script_text,
                log_path=job_log_path,
                dry_run=args.dry_run,
            )
        finally:
            with active_lock:
                active_labels.discard(label)

    max_workers = min(args.group_workers, max(1, len(pending_jobs)))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_jobs = {
            executor.submit(run_pending_group, job): job
            for job in pending_jobs
        }
        for future in as_completed(future_jobs):
            user_name, equipment_name, filter_name, _, job_log_path = future_jobs[future]
            label = group_label(user_name, equipment_name, filter_name)
            try:
                destination = future.result()
                successful_stacks += 1
                if not args.dry_run:
                    LOGGER.debug("wrote %s (log: %s)", destination, job_log_path)
            except Exception as exc:
                if not args.dry_run:
                    write_failure_log(
                        job_log_path,
                        f"user={user_name} equipment={equipment_name} filter={filter_name}",
                        exc,
                    )
                failed_jobs.append(
                    {
                        "user": user_name,
                        "equipment": equipment_name,
                        "filter": filter_name,
                        "error": summarize_exception(exc),
                        "log_path": str(job_log_path),
                    }
                )
                LOGGER.error("%s failed: %s", label, summarize_exception(exc))
                LOGGER.debug("failure log: %s", job_log_path)
            completed += 1
            with active_lock:
                snapshot = sorted(active_labels)
            log_done(LOGGER, render_progress(completed, total_jobs, snapshot, run_started))

    all_users_links_created = rebuild_all_users_index(output_root, args.dry_run)

    log_summary(
        LOGGER,
        f"Summary: {successful_stacks} stacked · "
        f"{skipped_existing} skipped (exists) · "
        f"{skipped_small_groups} skipped (<{args.min_frames}) · "
        f"{len(failed_jobs)} failed",
    )
    log_step(
        LOGGER,
        f"rows: {stats['skipped_missing_source']} missing-source, "
        f"{stats['skipped_outside_input_dir']} outside-input_dir; "
        f"{all_users_links_created} all_users links",
    )
    if failed_jobs:
        for failed_job in failed_jobs:
            LOGGER.error(
                "  %s/%s/%s: %s (log: %s)",
                failed_job["user"],
                failed_job["equipment"],
                failed_job["filter"],
                failed_job["error"],
                failed_job["log_path"],
            )
        sys.exit(1)


if __name__ == "__main__":
    main()
