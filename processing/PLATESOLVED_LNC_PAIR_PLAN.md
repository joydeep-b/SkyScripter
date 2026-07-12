# Plate-Solved Wide-Field LNC Pair Plan (legacy reprojected-reference design)

> The implementation used for cross-rig SSA-LNC is now
> `processing/lnc/scripts/lnc_platesolved_ssa_pair.py` with
> `lnc_platesolved_ssa_pair`.  This document retains the earlier
> reprojected-reference proposal for design history; it is not a description of
> the active pipeline.

## Active native-background SSA-LNC implementation

The active path never resamples a science image.  It estimates smooth,
star-masked native background grids independently on reference `R` and target
`T`, maps only the sparse target-to-reference WCS/SIP control mesh, and applies
the resulting additive field directly to native target pixels:

```text
O(x_T, y_T) = B_R(Phi(x_T, y_T)) - g B_T(x_T, y_T)
C(x_T, y_T) = g T(x_T, y_T) + O(x_T, y_T)
```

`g` is independently measured from matched, locally background-subtracted star
aperture fluxes. `Phi` is evaluated through target `all_pix2world` and
reference `all_world2pix`; only the validated sparse mesh is passed to C.

Diagnostics retain full-resolution FITS products: the two native backgrounds,
mapped reference background, scaled target background, correction map, mapping
validity, and a separately re-estimated corrected-target background. PNG plots
and percentile metrics use deterministic strided float32 samples, bounded by
the requested sample limits; they do not concatenate full image planes.

The expression `B_R(Phi) - (g B_T + O)` is recorded only as
`offset_construction_closure_*`: it is an arithmetic integrity check and cannot
measure correction quality. The empirical metric is
`independent_corrected_background_*`, produced by a fresh native masked
trimmed-median background estimate on `C`, then compared to `B_R(Phi)` over the
mapped overlap.

The real-data matrix accepts `--workers`, `--threads`, and `--core-budget`.
`workers × threads` is rejected when it would exceed the budget. Pair
directories are isolated and results are written in fixed pair order, so
concurrent completion does not change the matrix rows or failure accounting.
Use `--workers 1` when storage or Siril contention is a concern.

## Goal

Perform local normalization correction (LNC) of a narrower field-of-view sub
against a wider field-of-view reference when the two were taken with very
different optics (for example, a 135 mm wide-field rig as the reference and a
600 mm narrow-field rig as the target).

In this regime, Siril `register -2pass` refuses to register the pair because the
plate scales differ too much, so the existing unregistered LNC path cannot
obtain a target-to-reference homography. A homography also cannot represent the
optical distortion difference between two different optical systems.

Instead, this plan derives the geometric relationship between the two images
from their plate-solved World Coordinate Systems (WCS), including SIP distortion
terms. The wide reference is resampled directly into the narrow sub's exact pixel
grid, after which the two images share one geometry and the existing
registered-pair LNC core can correct the sub with no changes to the C core.

This is the pair-level realization of step 3 ("Reproject the Clean Wide Master
to Each Narrow Reference") in `WIDE_FIELD_LNC_PIPELINE_PLAN.md`.

## Images and Symbols

- `R`: the wide-field, plate-solved photometric reference image.
- `T`: the narrower target sub to be corrected.
- `R_G`: the reference `R` resampled into the pixel geometry of `T`. This is the
  same object the wide-field plan calls `W_G`.
- `C`: the corrected target, returned in the original target geometry.
- `W_R, H_R`: reference width and height in pixels.
- `W_T, H_T`: target width and height in pixels.
- `x, y`: FITS/array pixel coordinates, origin at the first pixel, `x` the
  column index, `y` the row index, using the 0-based convention expected by
  `astropy.wcs` with `origin = 0`.
- `(alpha, delta)`: sky coordinates (right ascension, declination).

All operations are per channel/filter unless explicitly extended to RGB data.

## Photometric Model

The photometric model is unchanged from the existing registered LNC core. It is
a smooth local affine relation between reference and target intensity:

```text
R_G(x, y) ~= s(x, y) * T(x, y) + o(x, y)
```

where:

- `s(x, y)` is a smoothly varying multiplicative intensity scale field;
- `o(x, y)` is a smoothly varying additive offset/background field.

The corrected target is:

```text
C(x, y) = s(x, y) * T(x, y) + o(x, y)
```

`s` and `o` are estimated on a coarse grid from robust, star-excluded local
samples, then filled, smoothed, and bilinearly interpolated to every pixel, as
described in `processing/lnc/ALGORITHM.md`. Because `R_G` and `T` share one pixel
grid after reprojection, this is exactly the same-geometry problem the
registered core already solves: the field lookups use the identity transform
instead of a homography.

## Geometric Model

The geometry is defined entirely by the two plate solutions, not by star
matching. Define two WCS mappings:

- `Sky_T(x_T, y_T) = (alpha, delta)`: forward mapping of target pixels to sky
  coordinates using the target WCS, including SIP distortion. In astropy this is
  `target_wcs.all_pix2world`.
- `Pix_R(alpha, delta) = (x_R, y_R)`: inverse mapping of sky coordinates into
  reference pixels using the reference WCS, including SIP distortion. In astropy
  this is `reference_wcs.all_world2pix`.

The composite target-to-reference pixel map is:

```text
Phi(x_T, y_T) = Pix_R(Sky_T(x_T, y_T)) = (x_R, y_R)
```

`Phi` replaces the homography `M` of the unregistered core. It is a general,
distortion-aware mapping rather than a projective transform. It is never
inverted analytically; instead it is evaluated forward at every target pixel.

### Why a Single Inverse-Mapping Resample

The reprojected reference is computed by iterating over the output (target) grid
and pulling samples from the reference. For every target pixel `(x_T, y_T)`:

```text
(alpha, delta) = Sky_T(x_T, y_T)
(x_R, y_R)     = Pix_R(alpha, delta)
R_G(x_T, y_T)  = sample(R, x_R, y_R)
```

`sample(R, x_R, y_R)` is bilinear interpolation of the reference image at the
real-valued coordinate `(x_R, y_R)`. If `(x_R, y_R)` falls outside the reference
image, the output is set to NaN.

This is a single composite resample (target pixel -> sky -> reference pixel ->
interpolated value). It must not be implemented as a two-step "undistort the
reference, then redistort into the target" image pipeline, which would resample
twice and degrade quality. It also avoids materializing the full wide-field
image at the narrow scale.

The output `R_G` has:

- the same width and height as `T`;
- the same pixel grid and distortion geometry as `T`;
- pixel values pulled from `R`;
- NaN wherever `T` looks outside the reference footprint.

Because the narrow field is a subset of the wide field, `R_G` is expected to be
fully populated except possibly at thin distortion-driven edges. The registered
LNC core already rejects non-finite samples, so residual NaN borders are handled
naturally.

### Coordinate Convention Details

Care is required at three points:

1. Origin. Use `origin = 0` in astropy so pixel `(0, 0)` is the first array
   element. Mixing the FITS 1-based convention with 0-based array indexing
   shifts the whole solution by one pixel.
2. Axis order. `all_pix2world` and `all_world2pix` take `(x, y) = (column, row)`,
   while NumPy and `scipy.ndimage.map_coordinates` index as `(row, col) =
   (y, x)`. The resampler must be called with coordinates stacked as
   `[y_R, x_R]`.
3. Distortion. SIP terms are applied by the `all_*` (not `wcs_*`) astropy
   methods. If a plate solution lacks SIP, the mapping degrades gracefully to
   the linear WCS, giving correct alignment but no distortion correction.

## Value-Scale Alignment

The wide reference and the narrow sub may use different absolute value scales
(for example, a normalized-float master in `[0, 1]` versus an ADU-valued sub) and
different overall brightness because of differing aperture, throughput, and
exposure. The existing registered wrapper requires reference and target to share
a value scale, and the C core clamps the local scale field to
`[scale_min, scale_max]` (default `0.5 .. 2.0`).

To keep the fit well conditioned, `R_G` is pre-scaled by a single robust global
factor before LNC. Let `O` be the set of pixels where both `R_G` and `T` are
finite and unmasked. Define the robust global ratio:

```text
k = median_{(x,y) in O} R_G(x, y) / median_{(x,y) in O} T(x, y)
```

and replace `R_G` with the rescaled reference:

```text
R_G'(x, y) = R_G(x, y) / k
```

After this normalization the expected local multiplicative scale is near `1`, so
the LNC scale field stays inside `[scale_min, scale_max]` and the additive offset
field absorbs the smooth background difference. The factor `k` is recorded in the
diagnostics so the correction remains interpretable. The final corrected sub is
still defined by the same affine relation; `k` only sets the reference's working
units.

Note that LNC itself is invariant to a global rescaling of the reference, because
the per-node least-squares fit re-estimates `s` and `o`. The pre-scaling exists
only to satisfy the same-scale check and to keep `s` inside the configured
clamps; it does not change the underlying photometry.

## Algorithm

### 1. Prepare Inputs

Convert each input to FITS if needed. Open both with `astropy.wcs.WCS`.

### 2. Ensure Plate Solutions

- The reference is assumed already plate solved. Validate that it carries a
  usable 2D celestial WCS; record whether SIP distortion is present.
- For the target, use its embedded WCS if present. Otherwise plate solve it with
  Siril `platesolve` (distortion enabled where supported), writing the solution
  into a working FITS copy.

### 3. Reproject the Reference into Target Geometry

Evaluate the composite map and resample:

```text
for each target pixel (x_T, y_T):
    (alpha, delta) = Sky_T(x_T, y_T)
    (x_R, y_R)     = Pix_R(alpha, delta)
R_G = bilinear_sample(R, x_R, y_R)   # NaN outside the reference
```

Record the finite-coverage fraction and the median target/reference pixel-scale
ratio for diagnostics.

### 4. Align Value Scales

Compute the robust global ratio `k` over the finite overlap and form `R_G'` as
above.

### 5. Build Masks and Locally Normalize the Sub

Detect target stars on `T` directly. Detect reference stars on a NaN-filled copy
of `R_G'` (replace NaN with the finite background median only for the Siril
`findstar` input). Build one combined star/saturation mask in the shared `T`
geometry, then invoke the registered C binary directly with:

```text
reference = R_G'   (NaN preserved)
target    = T
mask      = combined mask
output    = C
```

Because `R_G'` and `T` share the same geometry, the correction is the standard
same-geometry estimate:

```text
R_G'(x, y) ~= s(x, y) * T(x, y) + o(x, y)
C(x, y)     = s(x, y) * T(x, y) + o(x, y)
```

`C` is written in the original target geometry, preserving the sub's science
header and adding LNC provenance.

### 6. Diagnostics

Retain:

- `R_G` (and/or `R_G'`): the reprojected reference in target geometry.
- the SIP-present flags for both images and the pixel-scale ratio.
- the finite-coverage fraction of `R_G`.
- the global value-scale factor `k`.
- the registered core's `scale_map`, `offset_map`, and node-validity report.
- the corrected sub `C`.

## Conservative Cross-Rig Settings

This pair is cross-rig, so the intent is to capture only the smooth background
and photometric scale relationship, not high-frequency differences in PSF,
sampling depth, or real structure between two optical systems. Use:

- larger fitting windows and grid spacing than ordinary sub-to-sub LNC;
- robust star and saturation masks;
- a robust background estimator (trimmed median);
- enough minimum samples per grid node to avoid noisy fields.

## Integration With the Existing Registered Core

Do not subprocess `lnc_registered_pair.py` as a whole. Follow the pattern already
used by `lnc_unregistered_pair.py`: import helper functions from
`lnc_registered_pair.py` and invoke the registered C binary
(`processing/lnc/bin/lnc_registered_pair`) directly. This is required because the
reprojected reference `R_G'` carries NaN borders, and the two consumers disagree
about NaN:

- The C core (`lnc_registered_standard.c`) rejects non-finite reference or target
  samples (`if (!isfinite(r) || !isfinite(t)) continue;`), so it must receive
  `R_G'` with NaN preserved so border nodes are excluded correctly.
- Siril `findstar`, used to build the star mask, needs finite pixels, so star
  detection on the reference must run on a NaN-filled copy of `R_G'`.

Subprocessing the registered wrapper would force one shared file into both paths.
Calling the binary directly lets the new wrapper feed each consumer the correct
variant and stamp plate-solve provenance.

Hard constraints inherited from the registered C core, which the wrapper must
satisfy before calling the binary:

- Inputs must be 2D monochrome FITS (`NAXIS == 2`). Reject cubes with a clear
  error; LNC operates per channel.
- `R_G'` and `T` must have identical dimensions. Build `R_G'` at exactly `T`'s
  shape and assert equality.
- The combined mask FITS marks excluded pixels as nonzero, must match the shared
  dimensions, and is built from both reference and target star detections (both
  already live in `T` geometry after reprojection).

Reusable helpers to import (already exported by `lnc_registered_pair.py`):
`normalize_input_path`, `find_siril_path`, `run_findstar`, `parse_star_list`,
`build_mask`, `choose_pipeline_value_scale`, `apply_output_format_for_value_scale`,
`default_diag_dir`, `read_shape`, `ensure_binary`, `write_wrapper_report`. Use
`lnc_registered_pair.py:main` as the structural template for the C invocation,
diagnostics normalization, and header/provenance steps.

## Assumptions

1. Both plate solutions are accurate enough that `Phi` maps corresponding sky
   positions to within a small fraction of a pixel after reprojection.
2. SIP distortion, when present, is correct; when absent, the linear WCS still
   gives correct alignment with no distortion correction.
3. The narrow field lies within the wide field, so `R_G` is essentially fully
   populated.
4. The local relation between `R_G'` and `T` is well approximated by a smooth
   affine intensity field `R_G' ~= s T + o`.
5. The target geometry is authoritative for the saved corrected sub.

## Risks and Mitigations

### Plate-Solve or Distortion Errors

A poor WCS or missing distortion solution creates sub-pixel mismatches between
`R_G` and `T`, biasing the LNC scale and offset fields.

Mitigation: record plate-solve coverage and residuals; report SIP presence;
prefer solutions with distortion; reject or warn when coverage is low.

### Resampling Quality

Upsampling a wide, lower-resolution reference into a fine narrow grid blurs the
reference. This is acceptable because LNC is a smooth, large-scale correction,
not a detail transfer.

Mitigation: use bilinear interpolation and keep windows/grid large relative to
the resampling blur.

### Brightness Mismatch Beyond the Scale Clamp

Cross-rig brightness differences can push the raw local scale outside
`[scale_min, scale_max]`.

Mitigation: pre-scale `R_G` by the robust global factor `k` so the local scale
stays near `1`; widen the clamps only if needed.

### Overfitting Real Extended Structure

If windows are too small, the correction may start matching genuine structure,
PSF, or depth differences rather than only background and photometric scale.

Mitigation: use larger windows and grid spacing than sub-to-sub LNC; inspect the
scale and offset maps.

## Implementation Pitfalls and Resolutions

These are the concrete mistakes most likely to occur. Each has a required
resolution.

1. Per-pixel Python loops over the WCS map. Catastrophically slow. Resolution:
   call `all_pix2world` and `all_world2pix` on flattened coordinate arrays once
   per tile; never loop pixel by pixel.

2. Pixel origin mismatch. Mixing FITS 1-based and array 0-based conventions
   shifts the whole solution by one pixel. Resolution: build the target grid with
   `np.arange` and call astropy with `origin = 0` everywhere.

3. Axis-order mismatch. `all_pix2world`/`all_world2pix` use `(x, y) = (col, row)`;
   `scipy.ndimage.map_coordinates` indexes `(row, col)`. Resolution: call
   `map_coordinates(ref_data, np.stack([y_R, x_R]), order=1, mode="constant",
   cval=np.nan)`.

4. Linear-only mapping when distortion exists. Using `wcs_pix2world`/`wcs_world2pix`
   ignores SIP. Resolution: always use the `all_*` methods so SIP is applied.

5. Non-convergent inverse SIP producing NaN coordinates. `all_world2pix` is
   iterative; some points may return NaN. Passing NaN coordinates to
   `map_coordinates` yields garbage. Resolution: detect non-finite `(x_R, y_R)`,
   and also out-of-bounds coordinates (`x_R < 0 or x_R > W_R - 1`, same for `y`),
   and force those output pixels to NaN explicitly; replace their coordinates with
   a safe dummy before sampling.

6. NaN handling conflict between the C core and Siril `findstar`. See
   "Integration With the Existing Registered Core". Keep NaN in `R_G'` for the
   core; use a NaN-filled copy only for reference star detection.

7. Degenerate value-scale factor. `k = median(R_G) / median(T)` blows up if the
   target median is near zero (for example, background-subtracted data).
   Resolution: compute medians over the finite, unmasked overlap only; if the
   denominator is not safely positive, fall back to `k = 1` and record the
   fallback. Note `k` is a conditioning step only (LNC re-fits `s` and `o`), so a
   fallback is safe, but it should be logged.

8. Frame mismatch between the two WCS solutions. If reference and target use
   different celestial frames (rare for plate solves, usually both ICRS),
   feeding RA/Dec from one directly into the other is wrong. Resolution: assume a
   common frame by default; if `RADESYS` differs, transform via `SkyCoord` before
   the inverse mapping.

9. astropy FITS WCS warnings. Header quirks raise `FITSFixedWarning`. Resolution:
   construct the WCS under a warnings filter so logs stay clean; do not silence
   real errors.

10. Output header provenance. The corrected sub must keep the original target
    science cards (exposure, date, filter) and may keep the target WCS.
    Resolution: pass the target working FITS (Siril `platesolve` preserves
    science cards and only adds WCS) and reuse the registered wrapper's
    header-preservation step; add an `LNCGEOM = platesolve` history note and
    record `k`, SIP-present flags, and coverage.

## Testing Strategy

Tests live in `tests/test_lnc_platesolved_pair.py` and load the wrapper with the
same `importlib` pattern as `tests/test_local_normalize_unregistered.py`. Three
layers, ordered by dependency cost:

1. Pure-Python unit tests (no Siril, no C binary). Fast, run always.
   - Reprojection geometry: build a target `WCS` and a reference `WCS` with known
     linear `CD` matrices at clearly different plate scales (for example 4x),
     both as `astropy` headers. Fill the reference with an analytic sky-dependent
     gradient. Reproject and assert `R_G` equals the analytic expectation at
     interior pixels within a small tolerance, and is NaN outside the reference
     footprint.
   - Round-trip sanity: a star placed at a known RA/Dec lands at the predicted
     pixel in both images (sub-pixel agreement).
   - Optional SIP: add small known SIP terms to one solution and assert the
     mapping shifts pixels by the expected distortion (mark `xfail`/skip if too
     tight to assert robustly).
   - Value-scale factor: `k` over a masked finite overlap, including the
     near-zero-denominator fallback to `k = 1`.

2. C-core integration test (builds the binary with `make`, no Siril). Mirrors the
   existing core tests' tolerance style (`after < before * 0.05`).
   - Write two synthetic FITS with WCS headers (via `WCS.to_header`) at different
     scales of the same smooth gradient field. Run the wrapper's reproject +
     pre-scale to produce `R_G'`, write a zero mask, and call
     `lnc_registered_pair` directly. Assert the corrected target matches `R_G'`
     within tolerance at interior pixels and that `scale_map.fits`/
     `offset_map.fits` are written.
   - Pass `--assume-solved` so no plate solving runs; geometry comes from the
     headers.

3. End-to-end test (requires Siril; skip when unavailable). Gate with
   `find_siril_path` in a `try/except` that calls `pytest.skip`. Solve a target
   with no WCS against a solved reference and assert the run completes and reduces
   background residual.

Determinism note: never make CI depend on Siril plate solving or network index
files. All correctness assertions must come from layers 1 and 2.

## Performance Implications

- Dominant cost: the reference `all_world2pix` iterative inverse-SIP solve over
  every output pixel. `all_pix2world` on the target is a direct evaluation and is
  cheap by comparison.
- Tile the reprojection. Reuse the tiling idea from
  `fetch_nsns_cutout.py:_iter_tiles` to bound peak memory and keep arrays
  cache-friendly. A tile of a few million pixels is a good default; expose a
  `--reproject-tile-pixels` knob.
- Memory budget per tile: the transient `float64` arrays (`x, y, ra, dec, x_R,
  y_R`) cost about `6 * tile_pixels * 8` bytes (roughly 200 MB at 4 Mpix). The
  full reference image is loaded once into RAM for sampling; wide-field masters
  are lower resolution, so this is usually modest.
- Store the resampled `R_G` as `float32`; keep WCS coordinates `float64` going
  into `map_coordinates` (it accepts a `(2, N)` float64 array). `float32`
  coordinates would add ~`6e-4` px error at 6000 px, acceptable but unnecessary.
- `map_coordinates` with `order = 1` is C-level and fast; it is not the
  bottleneck.
- The registered C core is already OpenMP-parallel; its cost is the same as an
  ordinary same-geometry LNC pair and unaffected by this plan.
- Avoid converting the inverse-SIP solve into Python-level iteration; rely on
  astropy's vectorized solver and only tile around it.

## Why a New Wrapper

This is implemented as a new pair wrapper,
`processing/lnc/scripts/lnc_platesolved_pair.py`, rather than an option inside
the unregistered wrapper, because the geometry source changes fundamentally:

```text
unregistered LNC:  Siril registration  -> homography M -> unregistered C core
plate-solved LNC:  plate-solve WCS+SIP  -> reproject R_G -> registered C core
```

The new wrapper reuses the existing helpers and the registered C core unchanged;
it only replaces "how the two images are placed in a common geometry."

## Summary

```text
1. Ensure R and T have plate-solved WCS (solve T with Siril if needed).
2. R_G(x_T, y_T) = sample(R, Pix_R(Sky_T(x_T, y_T)))     # SIP-aware resample
3. k = median(R_G) / median(T) over the finite overlap; R_G' = R_G / k
4. C = LNC_registered(reference = R_G', target = T)       # same-geometry core
5. Save C in target geometry plus reprojection and LNC diagnostics.
```

The key idea is that plate-solved WCS with SIP distortion supplies the geometric
relationship that Siril registration cannot, while the existing registered LNC
core supplies the smooth local scale and offset fields needed to transfer the
wide reference's background solution into the narrow sub.
