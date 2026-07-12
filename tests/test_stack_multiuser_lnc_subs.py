"""Tests for multi-user LNC stacking helpers and planning."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits

from processing.multiuser_lnc_common import (
    apply_drop_policy,
    build_lnc_group_manifest,
    extract_target_to_reference_homography,
    parse_report_rows,
    parse_sequence_file,
    plan_all_groups,
    prepare_group,
    PreparedGroup,
    render_siril_template,
    safe_name,
)
from processing.stack_multiuser_lnc_subs import default_output_root
from processing.stack_multiuser_lnc_subs import validate_registration_sequence
import processing.stack_multiuser_lnc_subs as stacker


def _write_fits(path: Path, value: float = 100.0) -> None:
    data = np.full((32, 32), value, dtype=np.float32)
    fits.writeto(path, data, overwrite=True)


def _write_report(tmp_path: Path, rows: list[dict]) -> Path:
    input_dir = tmp_path / "input"
    input_dir.mkdir(parents=True)
    report = {"input_dir": str(input_dir), "rows": rows}
    report_path = tmp_path / "filter_lookup_report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    return report_path, input_dir


def _write_measurements(tmp_path: Path, entries: list[tuple[str, float]]) -> Path:
    import csv

    path = tmp_path / "measurements.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["sub_path", "score", "star_count"])
        writer.writeheader()
        for sub_path, score in entries:
            writer.writerow({"sub_path": sub_path, "score": score, "star_count": 50})
    return path


def test_safe_name() -> None:
    assert safe_name("User One/Rig A") == "User_One_Rig_A"


def test_apply_drop_policy_keeps_reference_and_caps_drops() -> None:
    from processing.multiuser_lnc_common import GroupRow

    rows = [
        GroupRow("u", "e", "L", Path("/a.fit"), Path("/a.fit"), score=10.0),
        GroupRow("u", "e", "L", Path("/b.fit"), Path("/b.fit"), score=9.5),
        GroupRow("u", "e", "L", Path("/c.fit"), Path("/c.fit"), score=9.0),
        GroupRow("u", "e", "L", Path("/d.fit"), Path("/d.fit"), score=1.0),
        GroupRow("u", "e", "L", Path("/e.fit"), Path("/e.fit"), score=0.5),
    ]
    kept, dropped, summary = apply_drop_policy(rows, min_frames=3, drop_max_fraction=0.15)
    assert len(kept) >= 3
    assert kept[0].reference
    assert kept[0].score == 10.0
    assert summary["actual_drop_count"] <= 1


def test_render_registration_template(tmp_path: Path) -> None:
    template = tmp_path / "register.ssf"
    template.write_text(
        "setcpu ${SIRIL_THREADS}\nsetref ${SEQUENCE_NAME} ${REFERENCE_INDEX}\n",
        encoding="utf-8",
    )
    rendered = render_siril_template(
        template,
        {
            "SIRIL_THREADS": "4",
            "SEQUENCE_NAME": "pp_light",
            "REFERENCE_INDEX": "1",
        },
    )
    assert "setref pp_light 1" in rendered


def test_plan_all_groups(tmp_path: Path) -> None:
    report_path, input_dir = _write_report(tmp_path, [])
    user_dir = input_dir / "alice" / "rig"
    user_dir.mkdir(parents=True)
    subs = []
    scores = [8.0, 7.5, 7.0]
    for index, score in enumerate(scores, start=1):
        sub = user_dir / f"sub_{index}.fit"
        _write_fits(sub, value=score)
        subs.append(
            {
                "source_file": str(sub),
                "collection_file": str(sub),
                "final_filter": "L",
            }
        )
    report_path.write_text(json.dumps({"input_dir": str(input_dir), "rows": subs}), encoding="utf-8")
    measurements = _write_measurements(tmp_path, [(str(sub.resolve()), score) for sub, score in zip(
        [user_dir / f"sub_{i}.fit" for i in range(1, 4)],
        scores,
    )])
    output_root = tmp_path / "out"
    prepared, skipped, stats = plan_all_groups(
        report_path,
        measurements,
        output_root,
        min_frames=3,
        drop_max_fraction=0.15,
    )
    assert stats["eligible_rows"] == 3
    assert len(prepared) == 1
    assert len(skipped) == 0
    group = prepared[0]
    assert group.reference_row.reference
    assert group.reference_row.sequence_index == 1
    assert (group.work_dir / "pp_light_00001.fit").exists()


def test_parse_report_rows_skips_moon_filtered_rows(tmp_path: Path) -> None:
    report_path, input_dir = _write_report(tmp_path, [])
    user_dir = input_dir / "alice" / "rig"
    user_dir.mkdir(parents=True)
    rejected_sub = user_dir / "moon_rejected.fit"
    passed_sub = user_dir / "moon_passed.fit"
    _write_fits(rejected_sub, value=1.0)
    _write_fits(passed_sub, value=2.0)
    report_path.write_text(
        json.dumps(
            {
                "input_dir": str(input_dir),
                "rows": [
                    {
                        "source_file": str(rejected_sub),
                        "collection_file": str(rejected_sub),
                        "final_filter": "L",
                        "moon_status": "filtered_out",
                    },
                    {
                        "source_file": str(passed_sub),
                        "collection_file": str(passed_sub),
                        "final_filter": "L",
                        "moon_status": "passed",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    measurements = _write_measurements(
        tmp_path,
        [
            (str(rejected_sub.resolve()), 1.0),
            (str(passed_sub.resolve()), 2.0),
        ],
    )

    groups, stats = parse_report_rows(report_path, measurements)

    rows = groups[("alice", "rig", "L")]
    assert [row.source_file for row in rows] == [passed_sub]
    assert stats["total_rows"] == 2
    assert stats["eligible_rows"] == 1
    assert stats["skipped_moon_filtered"] == 1


def test_parse_sequence_and_homography(tmp_path: Path) -> None:
    seq_text = "\n".join(
        [
            "S pp_light 0 2 2 0 0 0",
            "I 0 0 64,64",
            "I 1 0 64,64",
            "R0 H 1 0 0 0 1 0 0 0 1",
            "R1 H 1 0 1 0 1 0 0 0 1",
        ]
    )
    seq_path = tmp_path / "pp_light.seq"
    seq_path.write_text(seq_text, encoding="utf-8")
    seq_info = parse_sequence_file(seq_path)
    array_h, meta = extract_target_to_reference_homography(
        seq_info,
        reference_index=1,
        target_index=2,
    )
    assert len(array_h) == 9
    assert meta["transform_validation_status"] == "not_available"


def test_build_lnc_group_manifest(tmp_path: Path) -> None:
    from processing.multiuser_lnc_common import GroupRow, assign_sequence_indices

    work_dir = tmp_path / "work"
    ref = work_dir / ".process" / "pp_light_00001.fit"
    tgt = work_dir / ".process" / "pp_light_00002.fit"
    ref.parent.mkdir(parents=True)
    _write_fits(ref)
    _write_fits(tgt)
    rows = [
        GroupRow("u", "e", "L", ref, ref, score=10.0, reference=True),
        GroupRow("u", "e", "L", tgt, tgt, score=9.0),
    ]
    assign_sequence_indices(rows)
    for row in rows:
        row.work_sequence_file = work_dir / ".process" / f"pp_light_{row.sequence_index:05d}.fit"
        row.corrected_sequence_file = work_dir / "corrected_sequence" / f"pp_light_{row.sequence_index:05d}.fit"
    prepared = prepare_group(("u", "e", "L"), rows, tmp_path / "out", {})
    seq_path = tmp_path / "pp_light.seq"
    seq_path.write_text(
        "\n".join(
            [
                "S pp_light 0 2 2 0 0 0",
                "I 0 0 32,32",
                "I 1 0 32,32",
                "R0 H 1 0 0 0 1 0 0 0 1",
                "R1 H 1 0 0 0 1 0 0 0 1",
            ]
        ),
        encoding="utf-8",
    )
    manifest = build_lnc_group_manifest(prepared, parse_sequence_file(seq_path))
    assert manifest["reference"]["sequence_index"] == 1
    assert len(manifest["targets"]) == 1


def _prepared_group_with_seq(tmp_path: Path, reference_field: int) -> PreparedGroup:
    from processing.multiuser_lnc_common import GroupRow, assign_sequence_indices

    rows = [
        GroupRow("u", "e", "L", tmp_path / "a.fit", tmp_path / "a.fit", score=10.0, reference=True),
        GroupRow("u", "e", "L", tmp_path / "b.fit", tmp_path / "b.fit", score=9.0),
    ]
    _write_fits(tmp_path / "a.fit")
    _write_fits(tmp_path / "b.fit")
    assign_sequence_indices(rows)
    prepared = prepare_group(("u", "e", "L"), rows, tmp_path / "out", {}, materialize=False)
    process_dir = prepared.work_dir / ".process"
    process_dir.mkdir(parents=True)
    for row in prepared.kept_rows:
        _write_fits(process_dir / f"pp_light_{row.sequence_index:05d}.fit")
    (process_dir / "pp_light_.seq").write_text(
        "\n".join(
            [
                f"S 'pp_light_' 1 2 2 5 {reference_field} 6 0 0 0",
                "I 1 1",
                "I 2 1",
                "R0 H 1 0 0 0 1 0 0 0 1",
                "R0 H 1 0 0 0 1 0 0 0 1",
            ]
        ),
        encoding="utf-8",
    )
    return prepared


def test_final_stack_fails_when_siril_changes_reference(tmp_path: Path) -> None:
    # The S line's reference field (index 6) is 1, but the final stack expects 0.
    prepared = _prepared_group_with_seq(tmp_path, reference_field=1)
    with pytest.raises(ValueError, match="Siril changed the registration reference"):
        validate_registration_sequence(prepared, expected_reference_index=0)


def test_initial_pass_keeps_reference_despite_siril_reselection(tmp_path: Path) -> None:
    # `register -2pass` picks its own internal reference (field index 6 = 1 here),
    # but the transforms-only pass must keep our quality-selected reference and not fail.
    prepared = _prepared_group_with_seq(tmp_path, reference_field=1)
    reference_before = prepared.reference_row
    seq_info = validate_registration_sequence(prepared, allow_internal_reference=True)
    assert prepared.reference_row is reference_before
    assert len(seq_info["matrices"]) == 2


def test_default_output_root(tmp_path: Path) -> None:
    report = tmp_path / "filter_lookup_report.json"
    report.write_text("{}", encoding="utf-8")
    assert default_output_root(report) == tmp_path / "per_user_ssa_lnc_stacks"
    assert default_output_root(report, "star-scale-additive") == tmp_path / "per_user_ssa_lnc_stacks"
    assert default_output_root(report, "local-linear") == tmp_path / "per_user_lnc_stacks"


def test_parse_args_defaults_to_ssa_lnc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["stack_multiuser_lnc_subs.py"])

    args = stacker.parse_args()

    assert args.photometric_model == "star-scale-additive"
    assert args.findstar_mode == "siril-default"
    assert args.lnc_execution_mode == "global-target"
    assert args.lnc_threads == 1
    assert args.lnc_target_workers == stacker.TOTAL_CPUS
    assert args.group_prep_workers == stacker.DEFAULT_GROUP_PREP_WORKERS
    assert args.star_scale_workers == stacker.DEFAULT_STAR_SCALE_WORKERS
    assert args.siril_workers == stacker.DEFAULT_SIRIL_WORKERS


def test_run_lnc_for_group_passes_ssa_options(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from processing.multiuser_lnc_common import GroupRow, assign_sequence_indices

    rows = [
        GroupRow("u", "e", "L", tmp_path / "a.fit", tmp_path / "a.fit", score=10.0, reference=True),
        GroupRow("u", "e", "L", tmp_path / "b.fit", tmp_path / "b.fit", score=9.0),
    ]
    _write_fits(tmp_path / "a.fit")
    _write_fits(tmp_path / "b.fit")
    assign_sequence_indices(rows)
    prepared = prepare_group(("u", "e", "L"), rows, tmp_path / "out", {}, materialize=False)
    for row in prepared.kept_rows:
        row.work_sequence_file.parent.mkdir(parents=True, exist_ok=True)
        _write_fits(row.work_sequence_file)

    captured: dict[str, object] = {}

    def fake_run_group_sequence_lnc(sequence_dir, sequence_name, **kwargs):
        captured["sequence_dir"] = sequence_dir
        captured["sequence_name"] = sequence_name
        captured.update(kwargs)
        output_dir = Path(kwargs["output_dir"])
        output_dir.mkdir(parents=True, exist_ok=True)
        for row in prepared.kept_rows:
            (output_dir / f"lnc_{row.work_sequence_file.stem}.fits").write_bytes(b"placeholder")
        return {
            "reference_index": 1,
            "skipped_sequence_indices": [],
            "c_summary_path": "",
            "star_scale_failures": {2: {"message": "too few stars"}},
        }

    monkeypatch.setattr(stacker, "run_group_sequence_lnc", fake_run_group_sequence_lnc)
    monkeypatch.setattr(stacker, "verify_fits_geometry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(stacker, "atomic_replace_corrected_files", lambda *_args, **_kwargs: None)

    args = SimpleNamespace(
        lnc_dir=tmp_path / "lnc",
        rebuild_lnc=False,
        lnc_execution_mode="group",
        lnc_target_workers=8,
        group_prep_workers=2,
        siril_workers=16,
        lnc_threads=4,
        lnc_workers=2,
        diagnostics=True,
        background_estimator="sample-median",
        photometric_model="star-scale-additive",
        findstar_mode="siril-default",
        star_scale_workers=12,
        star_scale_match_radius=3.5,
        star_scale_min_stars=25,
        star_scale_min_r2=0.95,
        star_scale_clip_sigma=2.0,
        star_scale_saturation_threshold=60000.0,
    )

    summary = stacker.run_lnc_for_group(prepared, args=args, siril_path="/usr/bin/siril", dry_run=False)

    assert captured["photometric_model"] == "star-scale-additive"
    assert captured["findstar_mode"] == "siril-default"
    assert captured["star_scale_match_radius"] == pytest.approx(3.5)
    assert captured["star_scale_min_stars"] == 25
    assert captured["star_scale_min_r2"] == pytest.approx(0.95)
    assert captured["star_scale_clip_sigma"] == pytest.approx(2.0)
    assert captured["star_scale_saturation_threshold"] == pytest.approx(60000.0)
    assert captured["star_scale_workers"] == 12
    assert summary["photometric_model"] == "star-scale-additive"
    assert summary["findstar_mode"] == "siril-default"
    assert summary["star_scale_failure_count"] == 1


def test_runtime_summary_includes_ssa_metadata(tmp_path: Path) -> None:
    group_summaries = [
        {
            "key": ["u", "e", "L"],
            "user": "u",
            "equipment": "e",
            "filter": "L",
            "status": "success",
            "state": "master_written",
            "lnc_threads": 4,
            "photometric_model": "star-scale-additive",
            "lnc_execution_mode": "global-target",
            "lnc_target_workers": 192,
            "group_prep_workers": stacker.DEFAULT_GROUP_PREP_WORKERS,
            "siril_workers": stacker.DEFAULT_SIRIL_WORKERS,
            "findstar_mode": "siril-default",
            "star_scale_workers": stacker.DEFAULT_STAR_SCALE_WORKERS,
            "star_scale_failure_count": 2,
            "lnc_summary": {
                "targets": [
                    {
                        "status": "success",
                        "sequence_index": 2,
                        "elapsed_seconds": 1.5,
                        "valid_fraction": 0.8,
                        "global_scale": 1.234,
                        "corrected_sequence_file": "out.fit",
                    }
                ]
            },
        }
    ]

    stacker.write_global_manifests(
        tmp_path,
        [],
        group_summaries,
        [],
        {"eligible_rows": 1},
        {
            "photometric_model": "star-scale-additive",
            "lnc_execution_mode": "global-target",
            "lnc_target_workers": 192,
            "group_prep_workers": stacker.DEFAULT_GROUP_PREP_WORKERS,
            "siril_workers": stacker.DEFAULT_SIRIL_WORKERS,
            "findstar_mode": "siril-default",
            "star_scale_workers": stacker.DEFAULT_STAR_SCALE_WORKERS,
            "star_scale_match_radius": 2.0,
            "star_scale_min_stars": 20,
            "star_scale_min_r2": 0.9,
            "star_scale_clip_sigma": 2.5,
            "star_scale_saturation_threshold": 65535.0,
        },
    )

    runtime_csv = (tmp_path / "lnc_runtime_summary.csv").read_text(encoding="utf-8")
    manifest = json.loads((tmp_path / "lnc_manifest.json").read_text(encoding="utf-8"))
    assert "photometric_model,findstar_mode" in runtime_csv
    assert "star-scale-additive,siril-default" in runtime_csv
    assert "1.234" in runtime_csv
    assert manifest["lnc_configuration"]["photometric_model"] == "star-scale-additive"


def test_lnc_target_command_uses_single_target_manifest(tmp_path: Path) -> None:
    from processing.multiuser_lnc_common import GroupRow

    ref = tmp_path / "ref.fit"
    target = tmp_path / "target.fit"
    out = tmp_path / "out.fit"
    rows = [GroupRow("u", "e", "L", ref, ref, score=10.0, reference=True)]
    prepared = prepare_group(("u", "e", "L"), rows, tmp_path / "stack", {}, materialize=False)
    manifest = {
        "params": {
            "background_estimator": "trimmed-median",
            "photometric_model": "star-scale-additive",
            "grid_spacing": 64,
            "window_size": 128,
            "min_samples": 1000,
            "trim_fraction": 0.1,
            "scale_min": 0.5,
            "scale_max": 2.0,
            "smooth_passes": 2,
            "min_valid_fraction": 0.3,
        },
        "reference": {"work_sequence_file": str(ref)},
    }
    target_entry = {
        "sequence_index": 2,
        "work_sequence_file": str(target),
        "corrected_sequence_file": str(out),
        "target_to_reference_homography": [1, 0, 0, 0, 1, 0, 0, 0, 1],
        "global_scale": 1.25,
    }

    command = stacker.lnc_target_command(
        stacker.LncTargetJob(
            prepared=prepared,
            manifest=manifest,
            target=target_entry,
            binary=tmp_path / "lnc_unregistered_pair",
            threads=1,
            diagnostics=False,
        )
    )

    assert "--threads" in command
    assert command[command.index("--threads") + 1] == "1"
    assert command[command.index("--photometric-model") + 1] == "star-scale-additive"
    assert command[command.index("--global-scale") + 1] == "1.25"
    assert command[-3:] == [str(ref), str(target), str(out)]


def test_global_lnc_scheduler_consumes_targets_before_all_prep_completes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    first_finalized = threading.Event()
    finalize_order: list[tuple[str, str, str]] = []
    p1 = SimpleNamespace(key=("u1", "e", "L"))
    p2 = SimpleNamespace(key=("u2", "e", "L"))

    args = SimpleNamespace(
        group_prep_workers=2,
        lnc_target_workers=2,
        lnc_threads=1,
        siril_workers=1,
        lnc_dir=tmp_path / "lnc",
        rebuild_lnc=False,
        dry_run=False,
        keep_intermediates=True,
    )

    def fake_prepare(prepared, **_kwargs):
        if prepared is p1:
            job = stacker.LncTargetJob(
                prepared=prepared,
                manifest={"reference": {"work_sequence_file": "ref.fit"}, "params": {}},
                target={
                    "sequence_index": 2,
                    "work_sequence_file": "target.fit",
                    "corrected_sequence_file": "out.fit",
                    "target_to_reference_homography": [1, 0, 0, 0, 1, 0, 0, 0, 1],
                },
                binary=tmp_path / "lnc_unregistered_pair",
                threads=1,
                diagnostics=False,
            )
            return stacker.PreparedGlobalLncGroup(prepared=prepared, summary={"key": prepared.key}, manifest={}, target_jobs=[job])
        assert first_finalized.wait(timeout=5), "scheduler did not finalize first group while second prep was pending"
        return stacker.PreparedGlobalLncGroup(prepared=prepared, summary={"key": prepared.key}, manifest=None, target_jobs=[], lnc_done=True)

    def fake_finalize(group, **_kwargs):
        finalize_order.append(group.prepared.key)
        if group.prepared is p1:
            first_finalized.set()
        return {"key": group.prepared.key, "status": "success"}

    monkeypatch.setattr(stacker, "ensure_lnc_binary", lambda *_args, **_kwargs: tmp_path / "lnc_unregistered_pair")
    monkeypatch.setattr(stacker, "prepare_group_for_global_lnc", fake_prepare)
    monkeypatch.setattr(
        stacker,
        "run_lnc_target_job",
        lambda job: {"sequence_index": job.target["sequence_index"], "status": "success"},
    )
    monkeypatch.setattr(stacker, "finalize_global_lnc_group", fake_finalize)

    summaries, failures = stacker.process_groups_with_global_lnc(
        [p1, p2],
        args=args,
        siril_path="siril-cli",
        values={},
    )

    assert failures == 0
    assert len(summaries) == 2
    assert finalize_order[0] == p1.key
