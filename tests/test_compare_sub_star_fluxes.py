from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "analysis" / "compare_sub_star_fluxes.py"


def load_flux_compare_module():
    spec = importlib.util.spec_from_file_location("compare_sub_star_fluxes", SCRIPT_PATH)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def gaussian_image(
    *,
    shape: tuple[int, int] = (64, 64),
    x: float = 32.0,
    y: float = 31.0,
    amplitude: float = 1200.0,
    sigma: float = 1.2,
    background: float = 100.0,
) -> np.ndarray:
    yy, xx = np.mgrid[0 : shape[0], 0 : shape[1]]
    star = amplitude * np.exp(-0.5 * (((xx - x) / sigma) ** 2 + ((yy - y) / sigma) ** 2))
    return (background + star).astype(np.float32)


def aperture_signal(data: np.ndarray, *, x: float, y: float, radius: float, background: float) -> float:
    yy, xx = np.mgrid[0 : data.shape[0], 0 : data.shape[1]]
    mask = (xx - x) ** 2 + (yy - y) ** 2 <= radius * radius
    return float(np.sum(data[mask] - background))


def test_resolve_existing_image_path_reports_missing_input(tmp_path: Path) -> None:
    module = load_flux_compare_module()
    missing = tmp_path / "does not exist" / "sub.fit"

    with pytest.raises(FileNotFoundError, match="image_b not found"):
        module.resolve_existing_image_path(missing, label="image_b")


def test_prepare_siril_input_stages_paths_with_spaces(tmp_path: Path) -> None:
    module = load_flux_compare_module()
    source_dir = tmp_path / "folder with spaces"
    source_dir.mkdir()
    source = source_dir / "sub with spaces.fit"
    data = np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float32)
    fits.writeto(source, data, overwrite=True)

    staged, report = module.prepare_siril_input(
        source,
        temp_dir=tmp_path / "temp",
        siril_path="unused-for-fits",
        timeout=1.0,
        label="image_b",
    )

    assert staged.name == "image_b.fit"
    assert " " not in staged.name
    assert report["staged_for_siril"] is True
    assert np.allclose(fits.getdata(staged), data)


def test_run_flux_findstar_defaults_to_siril_findstar(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = load_flux_compare_module()
    captured: dict[str, str] = {}
    star_list = tmp_path / "stars.lst"

    def fake_run_siril(siril_path, work_dir, script, context, timeout):
        captured["script"] = script
        captured["context"] = context
        star_list.write_text("# x y fwhm roundness\n10 20 3 0.9\n", encoding="utf-8")
        return SimpleNamespace(stdout="", stderr="")

    monkeypatch.setattr(module, "run_siril", fake_run_siril)

    report = module.run_flux_findstar(tmp_path / "image.fit", star_list, "siril-cli", 5.0, mode="siril-default")

    assert "setfindstar" not in captured["script"]
    assert "findstar -out=stars.lst" in captured["script"]
    assert "siril-default" in captured["context"]
    assert report["findstar_mode"] == "siril-default"
    assert report["setfindstar_command"] is None


def test_run_flux_findstar_can_use_lnc_tuned_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = load_flux_compare_module()
    captured: dict[str, str] = {}
    star_list = tmp_path / "stars.lst"

    def fake_run_siril(siril_path, work_dir, script, context, timeout):
        captured["script"] = script
        star_list.write_text("# x y fwhm roundness\n10 20 3 0.9\n", encoding="utf-8")
        return SimpleNamespace(stdout="", stderr="")

    monkeypatch.setattr(module, "run_siril", fake_run_siril)

    report = module.run_flux_findstar(tmp_path / "image.fit", star_list, "siril-cli", 5.0, mode="lnc-tuned")

    assert module.LNC_TUNED_FINDSTAR_COMMAND in captured["script"]
    assert "findstar -out=stars.lst" in captured["script"]
    assert report["findstar_mode"] == "lnc-tuned"
    assert report["setfindstar_command"] == module.LNC_TUNED_FINDSTAR_COMMAND


def test_percentile_axis_limit_focuses_plot_on_main_flux_cloud() -> None:
    module = load_flux_compare_module()

    lower, upper = module.percentile_axis_limit([0.0, 10.0, 20.0, 30.0, 10000.0], 75.0)

    assert lower == pytest.approx(0.0)
    assert upper < 10000.0
    assert upper == pytest.approx(30.0 * 1.05)


def test_residual_axis_limit_uses_visible_percentile_clipped_points() -> None:
    module = load_flux_compare_module()
    radii = module.ApertureRadii(aperture=3.0, annulus_inner=5.0, annulus_outer=8.0)

    def row(match_id: int, flux_a: float, flux_b: float):
        match = module.StarMatch(
            reference_index=match_id,
            target_index=match_id,
            x_a=flux_a,
            y_a=0.0,
            x_b=flux_a,
            y_b=0.0,
            x_b_registered=flux_a,
            y_b_registered=0.0,
            distance_px=0.0,
            fwhm_a=2.0,
            fwhm_b=2.0,
        )
        return module.FluxRow(
            match_id=match_id,
            match=match,
            phot_a=module.PhotometryResult(flux_a, 0.0, flux_a, 100.0, 10, 20, radii, ()),
            phot_b=module.PhotometryResult(flux_b, 0.0, flux_b, 100.0, 10, 20, radii, ()),
            flags=[],
            used_for_fit=True,
        )

    lower, upper = module.residual_axis_limit_for_visible_points(
        [row(1, 10.0, 11.0), row(2, 20.0, 19.0), row(3, 10000.0, 50000.0)],
        scale=1.0,
        x_limits=(0.0, 30.0),
        y_limits=(0.0, 30.0),
    )

    assert lower == pytest.approx(-1.1)
    assert upper == pytest.approx(1.1)


def test_match_star_centers_applies_homography_and_radius_cut() -> None:
    module = load_flux_compare_module()
    reference = [
        SimpleNamespace(x=15.0, y=20.0, fwhm=3.0),
        SimpleNamespace(x=40.0, y=42.0, fwhm=3.5),
    ]
    target = [
        SimpleNamespace(x=13.0, y=24.0, fwhm=3.0),
        SimpleNamespace(x=38.0, y=46.0, fwhm=3.5),
        SimpleNamespace(x=80.0, y=90.0, fwhm=3.0),
    ]
    target_to_reference = np.array([[1.0, 0.0, 2.0], [0.0, 1.0, -4.0], [0.0, 0.0, 1.0]])

    matches = module.match_star_centers(reference, target, target_to_reference, match_radius=1.0)

    assert len(matches) == 2
    assert [match.reference_index for match in matches] == [0, 1]
    assert [match.target_index for match in matches] == [0, 1]
    assert all(match.distance_px == pytest.approx(0.0) for match in matches)


def test_star_matchability_summary_reports_unique_match_counts() -> None:
    module = load_flux_compare_module()
    reference = [
        SimpleNamespace(x=15.0, y=20.0, fwhm=3.0),
        SimpleNamespace(x=40.0, y=42.0, fwhm=3.5),
        SimpleNamespace(x=80.0, y=90.0, fwhm=3.0),
    ]
    target = [
        SimpleNamespace(x=13.0, y=24.0, fwhm=3.0),
        SimpleNamespace(x=38.0, y=46.0, fwhm=3.5),
        SimpleNamespace(x=130.0, y=130.0, fwhm=3.0),
    ]
    target_to_reference = np.array([[1.0, 0.0, 2.0], [0.0, 1.0, -4.0], [0.0, 0.0, 1.0]])

    summary = module.star_matchability_summary(reference, target, target_to_reference, match_radius=1.0)

    assert summary["reference_stars"] == 3
    assert summary["target_stars"] == 3
    assert summary["finite_transformed_target_stars"] == 3
    assert summary["within_radius_before_unique_matching"] == 2
    assert summary["unique_matches_within_radius"] == 2
    assert summary["within_radius_fraction"] == pytest.approx(2 / 3)
    assert summary["within_threshold_counts"]["2px"] == 2


def test_aperture_photometry_recovers_background_subtracted_flux(tmp_path: Path) -> None:
    module = load_flux_compare_module()
    image_path = tmp_path / "synthetic.fit"
    data = gaussian_image(x=28.0, y=30.0, amplitude=900.0, sigma=1.0, background=100.0)
    fits.writeto(image_path, data, overwrite=True)
    loaded = module.read_fits_data(image_path)
    radii = module.ApertureRadii(aperture=4.0, annulus_inner=8.0, annulus_outer=11.0)

    result = module.measure_aperture_flux(
        loaded,
        x=28.0,
        y=30.0,
        radii=radii,
        saturation_threshold=65535.0,
    )

    expected = aperture_signal(data, x=28.0, y=30.0, radius=4.0, background=100.0)
    assert result.flags == ()
    assert result.background == pytest.approx(100.0, abs=0.05)
    assert result.flux == pytest.approx(expected, rel=0.01)
    assert result.snr is not None
    assert result.snr > 0.0


def test_aperture_photometry_rejects_edge_and_saturated_pixels() -> None:
    module = load_flux_compare_module()
    radii = module.ApertureRadii(aperture=3.0, annulus_inner=5.0, annulus_outer=8.0)
    data = np.full((32, 32), 100.0, dtype=np.float32)

    edge = module.measure_aperture_flux(data, x=3.0, y=3.0, radii=radii, saturation_threshold=65535.0)
    assert "edge" in edge.flags
    assert edge.flux is None

    saturated_data = gaussian_image(shape=(40, 40), x=20.0, y=20.0, amplitude=500.0, background=100.0)
    saturated_data[20, 20] = 65535.0
    saturated = module.measure_aperture_flux(
        saturated_data,
        x=20.0,
        y=20.0,
        radii=radii,
        saturation_threshold=65535.0,
    )
    assert "saturated" in saturated.flags
    assert saturated.flux is None


def test_robust_scale_fit_clips_flux_ratio_outlier() -> None:
    module = load_flux_compare_module()
    flux_a = np.arange(1, 21, dtype=np.float64) * 100.0
    flux_b = flux_a * 2.25
    flux_b[4] = flux_a[4] * 12.0

    fit = module.robust_scale_fit(flux_a, flux_b, clip_sigma=3.5, max_iterations=4, min_points=5)

    assert fit.ok
    assert fit.scale == pytest.approx(2.25)
    assert fit.n_initial == 20
    assert fit.n_used == 19
    assert fit.clipped == 1
    assert not fit.kept_mask[4]


def test_default_robust_scale_fit_uses_tighter_ratio_clipping() -> None:
    module = load_flux_compare_module()
    flux_a = np.arange(1, 11, dtype=np.float64) * 1000.0
    ratios = np.array([2.0, 2.01, 1.99, 2.005, 1.995, 2.0, 2.01, 1.99, 2.0, 2.16])
    flux_b = flux_a * ratios

    fit = module.robust_scale_fit(flux_a, flux_b)

    assert fit.ok
    assert fit.scale == pytest.approx(2.0, rel=0.01)
    assert fit.n_used == 9
    assert fit.clipped == 1
    assert not fit.kept_mask[9]


def test_fit_report_includes_r_squared_for_kept_stars() -> None:
    module = load_flux_compare_module()
    radii = module.ApertureRadii(aperture=3.0, annulus_inner=5.0, annulus_outer=8.0)
    args = module.parse_args(["a.fit", "b.fit"])
    args.min_fit_stars = 3

    rows = []
    for index, flux_a in enumerate((100.0, 200.0, 300.0), start=1):
        match = module.StarMatch(index, index, flux_a, 0.0, flux_a, 0.0, flux_a, 0.0, 0.0, 2.0, 2.0)
        rows.append(
            module.FluxRow(
                match_id=index,
                match=match,
                phot_a=module.PhotometryResult(flux_a, 0.0, flux_a, 100.0, 10, 20, radii, ()),
                phot_b=module.PhotometryResult(2.0 * flux_a, 0.0, 2.0 * flux_a, 100.0, 10, 20, radii, ()),
                flags=[],
            )
        )

    report = module.apply_robust_fit(rows, args=args)

    assert report["robust_median_ratio"]["r_squared"] == pytest.approx(1.0)
    assert report["through_origin_least_squares_fit"]["r_squared"] == pytest.approx(1.0)
    assert report["free_intercept_fit"]["r_squared"] == pytest.approx(1.0)


def test_analyze_matches_filters_close_neighbors_and_nonpositive_flux() -> None:
    module = load_flux_compare_module()
    args = module.parse_args(["a.fit", "b.fit"])
    args.saturation_threshold = 65535.0
    args.min_snr = 0.0
    args.isolation_radius = 6.0
    args.min_flux = 0.0
    args.max_flux = None

    height = 60
    reference_stars = [
        SimpleNamespace(x=20.0, y=height - 1 - 20.0, fwhm=2.0),
        SimpleNamespace(x=23.0, y=height - 1 - 20.0, fwhm=2.0),
    ]
    target_stars = [
        SimpleNamespace(x=20.0, y=height - 1 - 20.0, fwhm=2.0),
        SimpleNamespace(x=23.0, y=height - 1 - 20.0, fwhm=2.0),
    ]
    match = module.StarMatch(
        reference_index=0,
        target_index=0,
        x_a=20.0,
        y_a=height - 1 - 20.0,
        x_b=20.0,
        y_b=height - 1 - 20.0,
        x_b_registered=20.0,
        y_b_registered=height - 1 - 20.0,
        distance_px=0.0,
        fwhm_a=2.0,
        fwhm_b=2.0,
    )
    data_a = np.full((height, height), 100.0, dtype=np.float32)
    data_b = np.full((height, height), 100.0, dtype=np.float32)

    rows = module.analyze_matches(
        matches=[match],
        reference_stars=reference_stars,
        target_stars=target_stars,
        data_a=data_a,
        data_b=data_b,
        args=args,
    )

    assert rows[0].phot_a.flux == pytest.approx(0.0)
    assert "a_close_neighbor" in rows[0].flags
    assert "b_close_neighbor" in rows[0].flags
    assert "a_nonpositive_flux" in rows[0].flags
    assert "b_nonpositive_flux" in rows[0].flags
