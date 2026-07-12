"""Tests for the native-geometry plate-solved SSA-LNC path.

These tests deliberately exercise the C core directly: Siril star detection and
online plate solving are orchestration dependencies, not correctness dependencies.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits
from astropy.wcs import WCS
from scipy.ndimage import gaussian_filter


REPO_ROOT = Path(__file__).resolve().parents[1]
LNC_DIR = REPO_ROOT / "processing" / "lnc"
SSA_BINARY = LNC_DIR / "bin" / "lnc_platesolved_ssa_pair"
WRAPPER_PATH = LNC_DIR / "scripts" / "lnc_platesolved_ssa_pair.py"
MATRIX_PATH = LNC_DIR / "scripts" / "run_platesolved_ssa_test_matrix.py"
STAR_SCALE_PATH = LNC_DIR / "scripts" / "lnc_star_scale.py"


def load_module(path: Path, name: str):
    sys.path.insert(0, str(LNC_DIR / "scripts"))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def wrapper():
    return load_module(WRAPPER_PATH, "lnc_platesolved_ssa_pair_test")


@pytest.fixture(scope="module")
def star_scale():
    return load_module(STAR_SCALE_PATH, "lnc_platesolved_ssa_star_scale_test")


@pytest.fixture(scope="module")
def matrix_runner():
    return load_module(MATRIX_PATH, "run_platesolved_ssa_test_matrix_test")


def make_wcs(
    *,
    width: int,
    height: int,
    scale_arcsec: float,
    rotation_degrees: float = 0.0,
    crval: tuple[float, float] = (120.0, 22.0),
    sip: bool = False,
) -> WCS:
    """Build a TAN or fifth-order TAN-SIP WCS with a non-singular CD matrix."""
    wcs = WCS(naxis=2)
    wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    wcs.wcs.cunit = ["deg", "deg"]
    wcs.wcs.crval = crval
    wcs.wcs.crpix = [(width + 1) / 2.0, (height + 1) / 2.0]
    scale = scale_arcsec / 3600.0
    theta = np.deg2rad(rotation_degrees)
    wcs.wcs.cd = scale * np.array(
        [[-np.cos(theta), np.sin(theta)], [np.sin(theta), np.cos(theta)]],
        dtype=float,
    )
    if not sip:
        return wcs

    header = wcs.to_header()
    header["CTYPE1"] = "RA---TAN-SIP"
    header["CTYPE2"] = "DEC--TAN-SIP"
    header["A_ORDER"] = 5
    header["B_ORDER"] = 5
    # Representative fifth-order SIP terms.  They are intentionally small but
    # sufficiently curved that a coarse mesh fails the sub-pixel gate.
    header["A_2_0"] = 2.0e-5
    header["A_0_2"] = -1.4e-5
    header["A_3_0"] = 2.0e-8
    header["A_1_2"] = -1.0e-8
    header["A_5_0"] = 1.5e-12
    header["B_2_0"] = -1.2e-5
    header["B_0_2"] = 1.8e-5
    header["B_1_2"] = 1.5e-8
    header["B_0_3"] = -1.2e-8
    header["B_0_5"] = -1.2e-12
    return WCS(header)


def write_wcs_fits(path: Path, data: np.ndarray, wcs: WCS) -> None:
    header = wcs.to_header(relax=True)
    header["RADESYS"] = "ICRS"
    fits.writeto(path, np.asarray(data, dtype=np.float32), header=header, overwrite=True)


def wcs_info(path: Path, data: np.ndarray, wcs: WCS, wrapper):
    write_wcs_fits(path, data, wcs)
    return wrapper.read_celestial_wcs(path)


def write_mapping_mesh(tmp_path: Path, wrapper, reference, target, *, spacing: int = 8):
    map_x, map_y, report = wrapper.build_mapping_mesh(
        reference,
        target,
        initial_spacing=spacing,
        max_error_pixels=0.12,
        min_overlap_fraction=0.75,
        max_refinements=4,
    )
    x_path, y_path = tmp_path / "map_x.fit", tmp_path / "map_y.fit"
    wrapper.write_mapping_fits(x_path, map_x, spacing=int(report["map_spacing"]), target=target, kind="x")
    wrapper.write_mapping_fits(y_path, map_y, spacing=int(report["map_spacing"]), target=target, kind="y")
    return x_path, y_path, report


def test_linear_wcs_mapping_and_frame_coordinates(tmp_path: Path, wrapper):
    reference = wcs_info(
        tmp_path / "reference.fit", np.zeros((240, 260)), make_wcs(width=260, height=240, scale_arcsec=1.0), wrapper
    )
    target = wcs_info(
        tmp_path / "target.fit", np.zeros((80, 90)), make_wcs(width=90, height=80, scale_arcsec=0.4, rotation_degrees=17), wrapper
    )
    points = np.array([[0.0, 0.0], [44.5, 39.5], [89.0, 79.0]])
    mapped = wrapper._world_to_reference(target, reference, points[:, 0], points[:, 1])
    ra, dec = target.wcs.all_pix2world(points[:, 0], points[:, 1], 0)
    expected = np.column_stack(reference.wcs.all_world2pix(ra, dec, 0))
    assert np.allclose(mapped, expected, atol=1e-8)
    assert np.isfinite(mapped).all()


def test_reference_stars_map_to_target_raster_coordinates(tmp_path: Path, wrapper):
    data = np.zeros((80, 90))
    reference = wcs_info(
        tmp_path / "reference.fit",
        data,
        make_wcs(width=90, height=80, scale_arcsec=1.0),
        wrapper,
    )
    target = wcs_info(
        tmp_path / "target.fit",
        data,
        make_wcs(width=90, height=80, scale_arcsec=1.0),
        wrapper,
    )
    stars = [
        SimpleNamespace(x=12.5, y=17.0),
        SimpleNamespace(x=45.0, y=63.5),
    ]
    mapped = wrapper.map_reference_stars_to_target(
        stars, reference, target
    )
    # Returned y coordinates are raster/FITS-array coordinates, ready for PIL.
    assert np.allclose(mapped[:, 0], [12.5, 45.0])
    assert np.allclose(mapped[:, 1], [62.0, 15.5])


def test_star_overlay_converts_wcs_array_y_to_siril_jpeg_y(
    tmp_path: Path, wrapper, monkeypatch
):
    from PIL import Image

    data = np.zeros((80, 90))
    reference = wcs_info(
        tmp_path / "reference.fit",
        data,
        make_wcs(width=90, height=80, scale_arcsec=1.0),
        wrapper,
    )
    target_path = tmp_path / "target.fit"
    target = wcs_info(
        target_path,
        data,
        make_wcs(width=90, height=80, scale_arcsec=1.0),
        wrapper,
    )
    stars = [SimpleNamespace(x=12.5, y=17.0)]
    report = {
        "matches": [
            {
                "reference_index": 0,
                "target_x_siril": 30.0,
                "target_y_siril": 40.0,
            }
        ]
    }

    def fake_run_siril(_siril_path, work_dir, _script, **_kwargs):
        Image.new("L", (90, 80), color=64).save(
            Path(work_dir) / "_target_autostretched.jpg"
        )
        return SimpleNamespace(stdout="", stderr="")

    monkeypatch.setattr(wrapper, "run_siril", fake_run_siril)
    result = wrapper.render_reference_stars_on_target(
        target_path,
        stars,
        report,
        reference,
        target,
        tmp_path,
        siril_path="siril",
        timeout=10,
    )
    image = np.asarray(Image.open(result["path"]).convert("RGB"))
    assert result["matched_pairs_drawn"] == 1
    # The reference + belongs at Siril/JPEG y=17, not FITS-array y=62.
    assert image[17, 13, 0] > 200
    assert image[17, 13, 1] < 80
    assert np.max(image[62, 13]) < 100
    # The corresponding target marker is blue.
    assert image[40, 30, 2] > 180


def test_angular_background_scales_resolve_per_native_wcs(tmp_path: Path, wrapper):
    reference = wcs_info(
        tmp_path / "reference.fit", np.zeros((120, 120)), make_wcs(width=120, height=120, scale_arcsec=2.0), wrapper
    )
    target = wcs_info(
        tmp_path / "target.fit", np.zeros((120, 120)), make_wcs(width=120, height=120, scale_arcsec=0.5), wrapper
    )
    args = SimpleNamespace(
        background_grid_arcmin=10.0,
        background_window_arcmin=20.0,
        reference_grid_spacing=None,
        reference_window_size=None,
        target_grid_spacing=None,
        target_window_size=None,
    )
    scales = wrapper.resolve_background_scales(args, reference, target)
    assert scales["resolved_native_pixels"] == {
        "reference_grid_spacing": 300,
        "reference_window_size": 600,
        "target_grid_spacing": 1200,
        "target_window_size": 2400,
    }
    args.target_window_size = 321
    overridden = wrapper.resolve_background_scales(args, reference, target)
    assert overridden["resolved_native_pixels"]["target_window_size"] == 321
    assert overridden["pixel_overrides"]["target_window_size"] == 321


def test_fifth_order_sip_mesh_refines_and_meets_error_gate(tmp_path: Path, wrapper):
    reference = wcs_info(
        tmp_path / "reference.fit", np.zeros((360, 380)), make_wcs(width=380, height=360, scale_arcsec=0.9), wrapper
    )
    target = wcs_info(
        tmp_path / "target.fit", np.zeros((150, 160)), make_wcs(width=160, height=150, scale_arcsec=0.45, rotation_degrees=-11, sip=True), wrapper
    )
    map_x, map_y, report = wrapper.build_mapping_mesh(
        reference, target, initial_spacing=64, max_error_pixels=0.001, min_overlap_fraction=0.95, max_refinements=6
    )
    assert target.has_sip
    assert report["map_spacing"] < 64
    assert report["interpolation_max_reference_pixels"] <= 0.001
    assert np.isfinite(map_x).all() and np.isfinite(map_y).all()


def test_mapping_rejects_low_overlap_and_tolerance_failure(tmp_path: Path, wrapper):
    reference = wcs_info(
        tmp_path / "reference.fit", np.zeros((60, 60)), make_wcs(width=60, height=60, scale_arcsec=1.0), wrapper
    )
    partial = wcs_info(
        tmp_path / "partial.fit", np.zeros((160, 160)), make_wcs(width=160, height=160, scale_arcsec=1.0), wrapper
    )
    with pytest.raises(ValueError, match="overlap/error gates"):
        wrapper.build_mapping_mesh(reference, partial, initial_spacing=32, max_error_pixels=1.0, min_overlap_fraction=0.95, max_refinements=1)

    distorted = wcs_info(
        tmp_path / "distorted.fit", np.zeros((120, 120)), make_wcs(width=120, height=120, scale_arcsec=0.5, sip=True), wrapper
    )
    with pytest.raises(ValueError, match="overlap/error gates"):
        wrapper.build_mapping_mesh(reference, distorted, initial_spacing=64, max_error_pixels=1e-7, min_overlap_fraction=0.2, max_refinements=0)


def test_invalid_wcs_is_rejected(tmp_path: Path, wrapper):
    path = tmp_path / "invalid.fit"
    fits.writeto(path, np.zeros((16, 16), dtype=np.float32), overwrite=True)
    with pytest.raises(ValueError, match="usable 2D celestial WCS"):
        wrapper.read_celestial_wcs(path)


def test_mapped_native_star_scale_and_low_support_failure(star_scale):
    rng = np.random.default_rng(42)
    reference = np.full((120, 120), 20.0, dtype=float)
    target = np.full((120, 120), 20.0, dtype=float)
    stars = []
    target_stars = []
    for index, (x, y) in enumerate([(20, 20), (45, 35), (75, 24), (30, 75), (70, 80), (100, 55)]):
        flux = 500 + index * 90
        yy, xx = np.mgrid[:120, :120]
        reference += flux * np.exp(-((xx - x) ** 2 + (yy - (119 - y)) ** 2) / 8.0)
        target += (flux * 2.5) * np.exp(-((xx - (x - 3)) ** 2 + (yy - (119 - (y + 2))) ** 2) / 8.0)
        stars.append(SimpleNamespace(x=float(x), y=float(y), fwhm=2.5))
        target_stars.append(SimpleNamespace(x=float(x - 3), y=float(y + 2), fwhm=2.5))
    reference += rng.normal(0, 0.2, reference.shape)
    target += rng.normal(0, 0.2, target.shape)
    options = star_scale.StarScaleOptions(match_radius=0.5, min_fit_stars=5, min_r_squared=0.95, saturation_threshold=None)
    result = star_scale.estimate_star_scale_from_data(
        reference_data=reference,
        target_data=target,
        reference_stars=stars,
        target_stars=target_stars,
        target_to_reference_mapper=lambda points: points + np.array([3.0, -2.0]),
        options=options,
    )
    assert result["ok"]
    assert result["target_to_reference_scale"] == pytest.approx(1 / 2.5, rel=0.03)
    assert result["used_stars"] >= 5
    low_support = star_scale.estimate_star_scale_from_data(
        reference_data=reference,
        target_data=target,
        reference_stars=stars[:2],
        target_stars=target_stars[:2],
        target_to_reference_mapper=lambda points: points + np.array([3.0, -2.0]),
        options=options,
    )
    assert not low_support["ok"]
    assert low_support["message"] == "too_few_points"


def test_c_core_native_geometry_preserves_target_high_frequency(tmp_path: Path, wrapper):
    subprocess.run(["make", "-C", str(LNC_DIR), "bin/lnc_platesolved_ssa_pair"], check=True)
    ref_wcs = make_wcs(width=240, height=220, scale_arcsec=0.9)
    target_wcs = make_wcs(width=128, height=112, scale_arcsec=0.45, rotation_degrees=13, sip=True)
    reference_info = wcs_info(tmp_path / "ref.fit", np.zeros((220, 240)), ref_wcs, wrapper)
    target_info = wcs_info(tmp_path / "target.fit", np.zeros((112, 128)), target_wcs, wrapper)
    rx_y, rx_x = np.mgrid[:220, :240]
    reference_background = 1000.0 + 0.23 * rx_x + 0.17 * rx_y + 9.0 * np.sin(rx_x / 45.0)
    ref_path = tmp_path / "ref.fit"
    write_wcs_fits(ref_path, reference_background, ref_wcs)
    x_path, y_path, mesh_report = write_mapping_mesh(tmp_path, wrapper, reference_info, target_info)

    ty, tx = np.mgrid[:112, :128]
    mapped = wrapper._world_to_reference(target_info, reference_info, tx.ravel(), ty.ravel())
    mapped_background = (1000.0 + 0.23 * mapped[:, 0] + 0.17 * mapped[:, 1] + 9.0 * np.sin(mapped[:, 0] / 45.0)).reshape(112, 128)
    high_frequency = 8.0 * np.sin(tx * 1.7) * np.cos(ty * 1.4)
    scale, offset = 0.62, 37.0
    target = ((mapped_background - offset) / scale + high_frequency).astype(np.float32)
    target_path = tmp_path / "target.fit"
    write_wcs_fits(target_path, target, target_wcs)
    ref_mask, target_mask = tmp_path / "ref_mask.fit", tmp_path / "target_mask.fit"
    fits.writeto(ref_mask, np.zeros((220, 240), dtype=np.float32), overwrite=True)
    fits.writeto(target_mask, np.zeros((112, 128), dtype=np.float32), overwrite=True)
    output, diag = tmp_path / "corrected.fit", tmp_path / "diag"
    command = [
        str(SSA_BINARY), str(ref_path), str(target_path), str(ref_mask), str(target_mask), str(x_path), str(y_path), str(output),
        "--global-scale", str(scale), "--reference-grid-spacing", "24", "--reference-window-size", "60",
        "--target-grid-spacing", "18", "--target-window-size", "50", "--min-samples", "600",
        "--map-spacing", str(mesh_report["map_spacing"]), "--min-valid-fraction", "0.9",
        "--min-mapped-fraction", "0.95", "--diag-dir", str(diag), "--report", str(diag / "report.json"), "--threads", "2",
    ]
    subprocess.run(command, check=True)
    corrected = np.asarray(fits.getdata(output), dtype=float)
    assert corrected.shape == target.shape
    header = fits.getheader(output)
    assert header["CTYPE1"].endswith("SIP")
    assert header["LNCGEOM"] == "wcs-sip"
    # The correction is additive and smooth: high-pass target morphology must
    # survive as a scaled copy, never as reprojected reference detail.
    target_high = target - gaussian_filter(target, sigma=3)
    corrected_high = corrected - gaussian_filter(corrected, sigma=3)
    assert np.corrcoef((scale * target_high).ravel(), corrected_high.ravel())[0, 1] > 0.995
    assert np.median(np.abs(corrected_high - scale * target_high)) < 0.15
    report = json.loads((diag / "report.json").read_text())
    assert report["mapping"]["mapped_fraction"] > 0.95
    for name in ("reference_background_native.fits", "target_background_native.fits", "reference_background_mapped.fits", "offset_map.fits", "corrected_target_background_native.fits", "mapping_validity.fits"):
        assert (diag / name).exists()
    assert report["corrected_target_grid"]["valid_fraction"] > 0.9
    assert report["stage_timings_seconds"]["corrected_background_validation"] >= 0.0


def test_background_diagnostics_use_siril_jpegs_and_independent_validation(tmp_path: Path, wrapper, monkeypatch):
    diag = tmp_path / "diag"
    diag.mkdir()
    yy, xx = np.mgrid[:80, :100]
    mapped = (100.0 + 0.3 * xx + 0.2 * yy).astype(np.float32)
    scaled = (mapped - 4.0).astype(np.float32)
    offset = np.full_like(mapped, 4.0)
    corrected_background = (mapped + 0.5).astype(np.float32)
    for name, data in {
        "reference_background_native": mapped,
        "target_background_native": scaled,
        "reference_background_mapped": mapped,
        "scaled_target_background": scaled,
        "offset_map": offset,
        "corrected_target_background_native": corrected_background,
    }.items():
        fits.writeto(diag / f"{name}.fits", data, overwrite=True)

    calls: list[str] = []

    def fake_run_siril(_siril_path, _work_dir, script, **_kwargs):
        calls.append(script)
        for source_name, output_name in wrapper.BACKGROUND_VISUAL_NAMES.items():
            if f'load "{diag / f"{source_name}.fits"}"' not in script:
                continue
            if source_name == "offset_map":
                raise RuntimeError("signed map stretch rejected")
            from PIL import Image

            Image.new("L", (12, 8), color=127).save(diag / f"{output_name}.jpg")
            return SimpleNamespace(stdout="Running command: autostretch\nExecution time: 1 ms", stderr="")
        raise AssertionError(f"unexpected Siril script: {script}")

    monkeypatch.setattr(wrapper, "run_siril", fake_run_siril)
    metrics = wrapper.write_background_products(
        diag,
        siril_path="siril",
        timeout=10,
        metric_sample_pixels=200,
    )
    assert metrics["offset_construction_closure_rms"] == pytest.approx(0.0, abs=1e-6)
    assert metrics["independent_corrected_background_median"] == pytest.approx(-0.5, abs=1e-6)
    assert metrics["independent_corrected_background_rms"] == pytest.approx(0.5, abs=1e-6)
    assert len(calls) == 3
    assert all("autostretch -linked" in script for script in calls)
    assert all("savejpg " in script and " 100\n" in script for script in calls)
    assert metrics["siril_jpegs"]["files"]["offset_map"]["status"] == "failed"
    assert "signed map stretch rejected" in str(metrics["siril_jpegs"]["files"]["offset_map"]["error"])
    for name in (
        "reference_background_in_target_geometry",
        "target_background_scaled",
    ):
        assert (diag / f"{name}.jpg").exists()
        assert metrics["siril_jpegs"]["files"][name]["status"] == "succeeded"
    assert not (diag / "offset_map.jpg").exists()
    assert not (diag / "background_components.jpg").exists()
    assert not (diag / "background_profiles.png").exists()


def test_matrix_thread_budget_and_new_metric_columns(tmp_path: Path, matrix_runner):
    assert matrix_runner.resolve_pair_threads(workers=2, threads=None, core_budget=12) == 6
    assert matrix_runner.resolve_pair_threads(workers=3, threads=2, core_budget=8) == 2
    with pytest.raises(ValueError, match="must not exceed"):
        matrix_runner.resolve_pair_threads(workers=3, threads=3, core_budget=8)

    reference, target = tmp_path / "reference.fit", tmp_path / "target.fit"
    pair_dir = tmp_path / "pair"
    diagnostics = pair_dir / "diagnostics"
    diagnostics.mkdir(parents=True)
    report = {
        "background_metrics": {
            "independent_corrected_background_rms": 0.25,
            "offset_construction_closure_rms": 1e-9,
        },
        "timings_seconds": {"total": 12.5},
        "core_report": {"timing_seconds": 3.0},
    }
    (diagnostics / "platesolved_ssa_report.json").write_text(json.dumps(report), encoding="utf-8")
    row = matrix_runner.pair_row(reference, target, pair_dir, "succeeded")
    assert row["independent_corrected_background_rms"] == 0.25
    assert row["offset_construction_closure_rms"] == 1e-9
    assert row["wrapper_total_seconds"] == 12.5
    assert row["core_seconds"] == 3.0


def test_c_core_rejects_low_background_and_mapped_support(tmp_path: Path, wrapper):
    subprocess.run(["make", "-C", str(LNC_DIR), "bin/lnc_platesolved_ssa_pair"], check=True)
    ref = np.ones((64, 64), dtype=np.float32)
    target = np.ones((48, 48), dtype=np.float32)
    ref_info = wcs_info(tmp_path / "ref.fit", ref, make_wcs(width=64, height=64, scale_arcsec=1.0), wrapper)
    target_info = wcs_info(tmp_path / "target.fit", target, make_wcs(width=48, height=48, scale_arcsec=0.5), wrapper)
    x_path, y_path, mesh_report = write_mapping_mesh(tmp_path, wrapper, ref_info, target_info, spacing=8)
    ref_mask, target_mask = tmp_path / "ref_mask.fit", tmp_path / "target_mask.fit"
    fits.writeto(ref_mask, np.ones_like(ref), overwrite=True)
    fits.writeto(target_mask, np.ones_like(target), overwrite=True)
    base = [str(SSA_BINARY), str(tmp_path / "ref.fit"), str(tmp_path / "target.fit"), str(ref_mask), str(target_mask), str(x_path), str(y_path), str(tmp_path / "out.fit"), "--map-spacing", str(mesh_report["map_spacing"])]
    low_background = subprocess.run(base + ["--min-samples", "20"], text=True, capture_output=True)
    assert low_background.returncode != 0
    assert "Insufficient native background coverage" in low_background.stderr

    fits.writeto(ref_mask, np.zeros_like(ref), overwrite=True)
    fits.writeto(target_mask, np.zeros_like(target), overwrite=True)
    invalid_mesh = np.full(fits.getdata(x_path).shape, np.nan, dtype=np.float32)
    fits.writeto(x_path, invalid_mesh, overwrite=True)
    mapped = subprocess.run(base + ["--min-samples", "20", "--min-mapped-fraction", "0.5"], text=True, capture_output=True)
    assert mapped.returncode != 0
    assert "Insufficient mapped coverage" in mapped.stderr
