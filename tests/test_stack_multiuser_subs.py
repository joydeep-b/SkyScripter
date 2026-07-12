"""Tests for multi-user stacking concurrency helpers."""

import json

from processing.stack_multiuser_subs import (
    configure_siril_threads,
    parse_report,
    threads_per_group,
)


def test_threads_per_group_divides_total_budget() -> None:
    assert threads_per_group(256, 4) == 64
    assert threads_per_group(10, 3) == 4


def test_configure_siril_threads_replaces_existing_setcpu() -> None:
    script = "requires 1.3.5\nsetcpu 140\nsetmem 0.7\n"

    configured = configure_siril_threads(script, 64)

    assert configured == "requires 1.3.5\nsetcpu 64\nsetmem 0.7\n"


def test_configure_siril_threads_inserts_after_requires() -> None:
    script = "requires 1.3.5\nsetmem 0.7\n"

    configured = configure_siril_threads(script, 64)

    assert configured == "requires 1.3.5\nsetcpu 64\nsetmem 0.7\n"


def test_parse_report_skips_moon_filtered_rows(tmp_path) -> None:
    input_dir = tmp_path / "input"
    rejected_source = input_dir / "user-a" / "scope-a" / "Light_R" / "rejected.fit"
    passed_source = input_dir / "user-a" / "scope-a" / "Light_R" / "passed.fit"
    rejected_source.parent.mkdir(parents=True)
    rejected_source.write_text("rejected", encoding="utf-8")
    passed_source.write_text("passed", encoding="utf-8")

    report_path = tmp_path / "filter_lookup_report.json"
    report_path.write_text(
        json.dumps(
            {
                "input_dir": str(input_dir),
                "rows": [
                    {
                        "final_filter": "R",
                        "source_file": str(rejected_source),
                        "moon_status": "filtered_out",
                    },
                    {
                        "final_filter": "R",
                        "source_file": str(passed_source),
                        "moon_status": "passed",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    groups, stats = parse_report(report_path)

    assert rejected_source not in groups[("user-a", "scope-a", "R")]
    assert groups[("user-a", "scope-a", "R")] == [passed_source]
    assert stats["skipped_moon_filtered"] == 1
