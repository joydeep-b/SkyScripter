# NSNS Reference Cutouts

This utility generates Northern Sky Narrowband Survey (NSNS) reference FITS files
in the same field of view, pixel grid, and WCS geometry as a plate-solved input
FITS image or three-plane FITS cube.

The output is intended for LNC/MSGC-style reference use. The script does not run
LNC; it only builds a same-geometry reference image that other processing steps
can consume.

## Quick Start

Create the default three-plane SHO reference:

```bash
python -m processing.nsns_reference.fetch_nsns_cutout \
  input_plate_solved.fit \
  nsns_sho_reference.fit
```

Create a single-channel reference:

```bash
python -m processing.nsns_reference.fetch_nsns_cutout \
  input_plate_solved.fit \
  nsns_halpha_reference.fit \
  --filter H
```

The input FITS must be either a 2D plate-solved image or a three-plane FITS cube
with a valid celestial WCS. For cubes, only the spatial axes define the output
geometry.

## Output Layout

By default, the script writes a three-plane FITS image:

```text
plane 0 = S = [SII]
plane 1 = H = H-alpha
plane 2 = O = [OIII]
```

With `--filter S`, `--filter H`, or `--filter O`, the output is a 2D FITS image
for the selected channel only.

All output pixels are `float32`. Emission-line units are Rayleighs.

## Filter Mapping

| CLI filter | NSNS channel | HiPS ID |
| --- | --- | --- |
| `S` | [SII] 671.7 nm + 673.0 nm | `simg.de/P/NSNS/DR0_2/sii` |
| `H` | H-alpha 656.3 nm | `simg.de/P/NSNS/DR0_2/halpha` |
| `O` | [OIII] 500.7 nm | `simg.de/P/NSNS/DR0_2/oiii` |

The RGB-like NSNS products are compressed visualization HiPS products and are not
used by this script.

## Useful Options

```text
--filter {S,H,O}              Write one channel instead of default SHO
--server URL                  HiPS2FITS endpoint
--min-coverage-fraction F     Required finite fraction per channel
--allow-partial-coverage      Warn instead of failing coverage checks
--timeout SECONDS             Astroquery timeout
--max-query-pixels N          Tile requests above this HiPS2FITS pixel limit
--query-retries N             Retries per tile after transient failures
--overwrite                   Replace existing output FITS
--log-level LEVEL             DEBUG, INFO, WARNING, or ERROR
```

Logs are emitted to stdout with Python `logging`. The script does not write a
JSON report. Large images are split into multiple same-WCS HiPS2FITS requests
and stitched back into one output image at the original resolution.

## Logged Summary

The stdout log includes:

- input and output paths;
- output mode and selected plane/filter order;
- WCS center, declination range, pixel scale, and SIP presence;
- queried HiPS IDs;
- finite coverage fraction and basic finite-pixel statistics per channel;
- warnings and completion status.

## FITS Provenance

The output FITS header records:

- NSNS output mode and data release;
- source FITS filename;
- HiPS2FITS server;
- per-plane filter labels and HiPS IDs;
- finite coverage fraction and median finite intensity per channel;
- `NSNSORD = S,H,O` for default SHO output.

## Limitations

NSNS DR0.2 provides scientific data as FITS HiPS, not monolithic FITS masters.
This script requests cutouts from those HiPS products.

Important survey limitations:

- Usable angular resolution is about 10 arcsec.
- Bright-star regions can contain star-subtraction or interpolation artifacts.
- OIII and SII can contain low-frequency grid artifacts.
- The survey covers the northern sky down to about declination `-16 deg`.
- The data are distributed under CC-BY-NC-SA; check license compatibility before
  redistribution or commercial use.

## LNC Usage

For a narrow H-alpha sub:

```text
W_G_H = NSNS_cutout(filter=H, geometry(N_ref_H))
N_j_corr_H = LNC(reference=W_G_H, target=N_j_H)
```

For multi-channel workflows, the default output supplies same-geometry SHO
reference planes that can be split or consumed by a later multi-channel pipeline.
