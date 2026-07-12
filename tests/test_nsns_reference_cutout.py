from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits
from astropy.wcs import WCS

from processing.nsns_reference import fetch_nsns_cutout as nsns


def _wcs_header(width: int = 20, height: int = 16, dec: float = 20.0) -> fits.Header:
    wcs = WCS(naxis=2)
    wcs.wcs.crpix = [width / 2.0, height / 2.0]
    wcs.wcs.cdelt = np.array([-0.001, 0.001])
    wcs.wcs.crval = [60.0, dec]
    wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    header = wcs.to_header()
    header["NAXIS"] = 2
    header["NAXIS1"] = width
    header["NAXIS2"] = height
    return header


def _write_solved_fits(path: Path, *, width: int = 20, height: int = 16, dec: float = 20.0) -> None:
    data = np.zeros((height, width), dtype=np.float32)
    fits.writeto(path, data, header=_wcs_header(width, height, dec), overwrite=True)


def _write_solved_cube(path: Path, *, width: int = 20, height: int = 16, dec: float = 20.0) -> None:
    data = np.zeros((3, height, width), dtype=np.float32)
    fits.writeto(path, data, header=_wcs_header(width, height, dec), overwrite=True)


def _args(input_path: Path, output_path: Path, **overrides) -> Namespace:
    values = {
        "input": input_path,
        "output": output_path,
        "filter": None,
        "server": "https://example.test/hips2fits",
        "min_coverage_fraction": 0.95,
        "allow_partial_coverage": False,
        "timeout": 30.0,
        "overwrite": False,
        "max_query_pixels": nsns.DEFAULT_MAX_QUERY_PIXELS,
        "query_retries": nsns.DEFAULT_QUERY_RETRIES,
        "log_level": "INFO",
    }
    values.update(overrides)
    return Namespace(**values)


def _mock_hips(monkeypatch: pytest.MonkeyPatch, *, value_by_hips: dict[str, float] | None = None):
    calls: list[str] = []
    value_by_hips = value_by_hips or {}

    def fake_query_with_wcs(*, hips, wcs, format):
        calls.append(hips)
        assert format == "fits"
        shape = wcs.array_shape or (16, 20)
        value = value_by_hips.get(hips, float(len(calls)))
        data = np.full(shape, value, dtype=np.float32)
        return fits.HDUList([fits.PrimaryHDU(data=data, header=wcs.to_header(relax=True))])

    monkeypatch.setattr(nsns, "hips2fits", SimpleNamespace(query_with_wcs=fake_query_with_wcs, server=""))
    return calls


def test_default_fetches_sho_and_writes_three_plane_fits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    input_path = tmp_path / "input.fit"
    output_path = tmp_path / "nsns_sho.fit"
    _write_solved_fits(input_path)
    calls = _mock_hips(monkeypatch)

    status = nsns.run(_args(input_path, output_path))

    assert status == 0
    assert calls == [
        "simg.de/P/NSNS/DR0_2/sii",
        "simg.de/P/NSNS/DR0_2/halpha",
        "simg.de/P/NSNS/DR0_2/oiii",
    ]
    with fits.open(output_path, memmap=False) as hdul:
        assert hdul[0].data.shape == (3, 16, 20)
        assert hdul[0].header["NSNSMODE"] == "SHO"
        assert hdul[0].header["NSNSORD"] == "S,H,O"
        assert hdul[0].header["NSNS1FLT"] == "S"
        assert hdul[0].header["NSNS2FLT"] == "H"
        assert hdul[0].header["NSNS3FLT"] == "O"


def test_single_filter_writes_2d_fits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    input_path = tmp_path / "input.fit"
    output_path = tmp_path / "nsns_h.fit"
    _write_solved_fits(input_path)
    calls = _mock_hips(monkeypatch)

    status = nsns.run(_args(input_path, output_path, filter="H"))

    assert status == 0
    assert calls == ["simg.de/P/NSNS/DR0_2/halpha"]
    with fits.open(output_path, memmap=False) as hdul:
        assert hdul[0].data.shape == (16, 20)
        assert hdul[0].header["NSNSMODE"] == "single-H"
        assert hdul[0].header["NSNS1FLT"] == "H"


def test_large_request_is_tiled_and_stitched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    input_path = tmp_path / "input.fit"
    output_path = tmp_path / "nsns_h.fit"
    _write_solved_fits(input_path, width=20, height=16)
    calls = _mock_hips(monkeypatch)

    status = nsns.run(_args(input_path, output_path, filter="H", max_query_pixels=150))

    assert status == 0
    assert len(calls) == 3
    with fits.open(output_path, memmap=False) as hdul:
        assert hdul[0].data.shape == (16, 20)
        assert np.all(hdul[0].data[:7] == 1.0)
        assert np.all(hdul[0].data[7:14] == 2.0)
        assert np.all(hdul[0].data[14:] == 3.0)


def test_parse_args_rejects_invalid_filter() -> None:
    with pytest.raises(SystemExit):
        nsns.parse_args(["input.fit", "output.fit", "--filter", "R"])


def test_rejects_input_without_celestial_wcs(tmp_path: Path) -> None:
    path = tmp_path / "plain.fit"
    fits.writeto(path, np.zeros((8, 8), dtype=np.float32), overwrite=True)

    _, shape, wcs = nsns.open_input_geometry(path)
    with pytest.raises(ValueError, match="celestial WCS"):
        nsns.validate_wcs(wcs, shape)


def test_accepts_three_plane_input_cube(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "cube.fit"
    output = tmp_path / "nsns_sho.fit"
    _write_solved_cube(path)
    calls = _mock_hips(monkeypatch)

    status = nsns.run(_args(path, output))

    assert status == 0
    assert len(calls) == 3
    with fits.open(output, memmap=False) as hdul:
        assert hdul[0].data.shape == (3, 16, 20)


def test_rejects_non_three_plane_cube(tmp_path: Path) -> None:
    path = tmp_path / "cube.fit"
    fits.writeto(path, np.zeros((4, 8, 8), dtype=np.float32), header=_wcs_header(8, 8), overwrite=True)

    with pytest.raises(ValueError, match="3-plane FITS cube"):
        nsns.open_input_geometry(path)


def test_fails_below_nsns_declination_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    input_path = tmp_path / "input.fit"
    output_path = tmp_path / "out.fit"
    _write_solved_fits(input_path, dec=-20.0)
    _mock_hips(monkeypatch)

    with pytest.raises(ValueError, match="below NSNS limit"):
        nsns.run(_args(input_path, output_path))


def test_partial_coverage_can_warn_instead_of_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    input_path = tmp_path / "input.fit"
    output_path = tmp_path / "out.fit"
    _write_solved_fits(input_path)

    def fake_query_with_wcs(*, hips, wcs, format):
        shape = wcs.array_shape or (16, 20)
        data = np.full(shape, np.nan, dtype=np.float32)
        data[0, 0] = 1.0
        return fits.HDUList([fits.PrimaryHDU(data=data, header=wcs.to_header(relax=True))])

    monkeypatch.setattr(nsns, "hips2fits", SimpleNamespace(query_with_wcs=fake_query_with_wcs, server=""))

    nsns.run(_args(input_path, output_path, filter="H", min_coverage_fraction=0.95, allow_partial_coverage=True))

    assert "finite coverage" in caplog.text
    assert output_path.exists()


def test_logs_summary_to_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    input_path = tmp_path / "input.fit"
    output_path = tmp_path / "nsns_h.fit"
    _write_solved_fits(input_path)
    _mock_hips(monkeypatch)
    nsns.configure_logging("INFO")

    status = nsns.main([str(input_path), str(output_path), "--filter", "H"])

    assert status == 0
    stdout = capsys.readouterr().out
    assert "Mode: single-H" in stdout
    assert "HiPS simg.de/P/NSNS/DR0_2/halpha" in stdout
