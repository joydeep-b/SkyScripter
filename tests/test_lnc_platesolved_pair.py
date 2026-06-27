from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits
from astropy.wcs import WCS


REPO_ROOT = Path(__file__).resolve().parents[1]
WRAPPER_PATH = REPO_ROOT / "processing" / "lnc" / "scripts" / "lnc_platesolved_pair.py"


def load_wrapper_module():
    sys.path.insert(0, str(REPO_ROOT / "processing" / "lnc" / "scripts"))
    spec = importlib.util.spec_from_file_location("lnc_platesolved_pair_test", WRAPPER_PATH)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def make_tan_wcs(
    *,
    width: int,
    height: int,
    scale_arcsec: float,
    crval: tuple[float, float] = (120.0, 22.0),
    crpix: tuple[float, float] | None = None,
) -> WCS:
    wcs = WCS(naxis=2)
    wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    wcs.wcs.cunit = ["deg", "deg"]
    wcs.wcs.crval = [crval[0], crval[1]]
    if crpix is None:
        crpix = ((width + 1) / 2.0, (height + 1) / 2.0)
    wcs.wcs.crpix = [crpix[0], crpix[1]]
    scale_deg = scale_arcsec / 3600.0
    wcs.wcs.cd = np.array([[-scale_deg, 0.0], [0.0, scale_deg]], dtype=np.float64)
    return wcs


def write_wcs_fits(path: Path, data: np.ndarray, wcs: WCS) -> None:
    header = wcs.to_header()
    header["RADESYS"] = "ICRS"
    fits.writeto(path, np.asarray(data, dtype=np.float32), header=header, overwrite=True)


def test_reproject_reference_to_target_grid_uses_wcs_mapping(tmp_path: Path):
    module = load_wrapper_module()
    ref_height = 96
    ref_width = 96
    target_height = 32
    target_width = 32
    yy, xx = np.mgrid[0:ref_height, 0:ref_width].astype(np.float32)
    reference = 10.0 + 2.0 * xx + 3.0 * yy
    ref_wcs = make_tan_wcs(width=ref_width, height=ref_height, scale_arcsec=1.0)
    target_wcs = make_tan_wcs(width=target_width, height=target_height, scale_arcsec=0.25)
    ref_path = tmp_path / "ref.fit"
    target_path = tmp_path / "target.fit"
    write_wcs_fits(ref_path, reference, ref_wcs)
    write_wcs_fits(target_path, np.zeros((target_height, target_width), dtype=np.float32), target_wcs)

    ref_info = module.read_celestial_wcs(ref_path)
    target_info = module.read_celestial_wcs(target_path)
    reprojected, report = module.reproject_reference_to_target_grid(
        reference,
        ref_info,
        target_info,
        tile_pixels=200,
    )

    y_target, x_target = np.mgrid[0:target_height, 0:target_width]
    ra, dec = target_info.wcs.all_pix2world(x_target.ravel(), y_target.ravel(), 0)
    x_ref, y_ref = ref_info.wcs.all_world2pix(ra, dec, 0)
    expected = (10.0 + 2.0 * x_ref + 3.0 * y_ref).reshape(target_height, target_width)
    assert report["finite_coverage_fraction"] == pytest.approx(1.0)
    assert np.allclose(reprojected, expected, atol=2e-4)


def test_reproject_reference_to_target_grid_marks_outside_footprint_nan(tmp_path: Path):
    module = load_wrapper_module()
    ref_height = 40
    ref_width = 40
    target_height = 48
    target_width = 48
    reference = np.ones((ref_height, ref_width), dtype=np.float32)
    ref_wcs = make_tan_wcs(width=ref_width, height=ref_height, scale_arcsec=1.0)
    target_wcs = make_tan_wcs(width=target_width, height=target_height, scale_arcsec=2.0)
    ref_path = tmp_path / "ref.fit"
    target_path = tmp_path / "target.fit"
    write_wcs_fits(ref_path, reference, ref_wcs)
    write_wcs_fits(target_path, np.zeros((target_height, target_width), dtype=np.float32), target_wcs)

    reprojected, report = module.reproject_reference_to_target_grid(
        reference,
        module.read_celestial_wcs(ref_path),
        module.read_celestial_wcs(target_path),
        tile_pixels=97,
    )

    assert 0.0 < report["finite_coverage_fraction"] < 1.0
    assert np.isnan(reprojected[0, 0])
    assert np.isfinite(reprojected[target_height // 2, target_width // 2])


def test_robust_reference_scale_factor_and_fallback():
    module = load_wrapper_module()
    reference = np.array([[np.nan, 20.0, 40.0], [60.0, 80.0, 100.0]], dtype=np.float32)
    target = reference / 4.0

    report = module.robust_reference_scale_factor(reference, target)

    assert report["factor"] == pytest.approx(4.0)
    assert report["fallback"] is False

    fallback = module.robust_reference_scale_factor(reference, np.zeros_like(reference))
    assert fallback["factor"] == pytest.approx(1.0)
    assert fallback["fallback"] is True


def test_prescale_places_reprojected_reference_on_target_value_scale(tmp_path: Path):
    module = load_wrapper_module()
    ref_height = 120
    ref_width = 120
    target_height = 48
    target_width = 48
    yy, xx = np.mgrid[0:ref_height, 0:ref_width].astype(np.float32)
    reference = 1200.0 + 1.8 * xx + 1.1 * yy + 15.0 * np.sin(xx / 29.0)
    ref_wcs = make_tan_wcs(width=ref_width, height=ref_height, scale_arcsec=1.0)
    target_wcs = make_tan_wcs(width=target_width, height=target_height, scale_arcsec=0.5)
    ref_path = tmp_path / "ref.fit"
    target_geom_path = tmp_path / "target_geom.fit"
    write_wcs_fits(ref_path, reference, ref_wcs)
    write_wcs_fits(target_geom_path, np.zeros((target_height, target_width), dtype=np.float32), target_wcs)

    reprojected, report = module.reproject_reference_to_target_grid(
        reference,
        module.read_celestial_wcs(ref_path),
        module.read_celestial_wcs(target_geom_path),
        tile_pixels=2048,
    )
    assert report["finite_coverage_fraction"] == pytest.approx(1.0)
    target = (reprojected / 3.25 + 7.0).astype(np.float32)

    scale_report = module.robust_reference_scale_factor(reprojected, target)
    scaled = reprojected / float(scale_report["factor"])
    finite = np.isfinite(scaled) & np.isfinite(target)

    assert scale_report["fallback"] is False
    assert np.median(scaled[finite]) == pytest.approx(np.median(target[finite]), rel=2e-3)
