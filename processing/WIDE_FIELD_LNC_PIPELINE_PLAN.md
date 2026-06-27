# Wide-Field Anchored LNC Pipeline Plan

## Goal

Use the widest-field rig to build a clean, gradient-corrected observational
reference, then reproject that reference into each narrower sub-stack's geometry
and locally normalize every narrow sub directly against it before stacking.

This is conceptually a combination of:

- MSGC's idea of using a cleaner, wider-field observational reference to define
  reliable large-scale sky structure.
- LNC's local affine model for matching one image to another with smoothly
  varying scale and offset fields.

The algorithm should be implemented as a separate orchestration pipeline, similar
in role to `stack_multiuser_lnc_subs.py`, because it introduces an additional
cross-rig reference-building and reference-correction phase before ordinary
sub-stack LNC.

## Images and Symbols

For each filter or color channel, define:

- `W_i`: calibrated subs from the widest-field rig.
- `W`: integrated wide-field master from the widest-field rig.
- `W_clean`: gradient-corrected wide-field master. This is the global
  large-scale reference.
- `G`: one narrower rig/session/filter sub-stack.
- `N_ref`: the selected reference sub for `G`.
- `N_j`: a member sub in `G`.
- `W_G`: `W_clean` resampled into the exact pixel geometry of `N_ref`.
- `N_j_corr`: sub `N_j` locally normalized directly against `W_G`.
- `M_G`: final integrated master for group `G`.

All operations are per channel/filter unless explicitly extended to RGB data.

## Core Photometric Model

The existing LNC model is a local affine photometric relation:

```text
R(x, y) ~= s(x, y) * T(x, y) + o(x, y)
```

where:

- `R` is the photometric reference image.
- `T` is the target image to be corrected.
- `s(x, y)` is a smoothly varying multiplicative intensity scale.
- `o(x, y)` is a smoothly varying additive offset/background term.

The corrected target is:

```text
C(x, y) = s(x, y) * T(x, y) + o(x, y)
```

The fields `s` and `o` are not estimated independently for every pixel. They are
estimated on a coarse grid from robust, star-excluded local samples, then filled,
smoothed, and interpolated. This makes LNC a large-scale correction field even
though it is applied to every output pixel.

## Geometric Model

The wide-field master and each narrower reference frame come from different
optics, so a simple shift, affine transform, or homography is not enough in
general. Each image should be plate solved with distortion terms.

Let:

- `P_N = (x_N, y_N)`: a pixel in the narrow reference geometry.
- `P_W = (x_W, y_W)`: a pixel in the wide master geometry.
- `Sky(P) = (alpha, delta)`: sky coordinates from pixel coordinates using WCS
  and SIP distortion.
- `Pix_W(alpha, delta)`: inverse WCS/SIP mapping from sky coordinates into
  wide-master pixel coordinates.

For every output pixel in `W_G`, compute:

```text
(alpha, delta) = Sky_N(P_N)
P_W = Pix_W(alpha, delta)
W_G(P_N) = sample(W_clean, P_W)
```

The output `W_G` has:

- the same width and height as `N_ref`;
- the same pixel grid as `N_ref`;
- the same local distortion geometry as `N_ref`;
- pixel values sampled from `W_clean`.

This should be a single composite inverse-mapping resample, not a two-step
"undistort wide, then redistort narrow" image operation. A single resampling pass
preserves quality and avoids unnecessary computation over the full wide-field
image.

## Algorithm

### 1. Build the Wide-Field Master

For each filter/channel:

```text
W = integrate({W_i})
```

The wide-field rig should be processed first because its integrated master will
become the large-scale reference for all narrower groups.

### 2. Clean the Wide-Field Master

Apply careful background subtraction or gradient correction to the wide master:

```text
W_clean = clean_background(W)
```

`W_clean` is assumed to preserve real large-scale sky structures while removing
instrumental and environmental gradients. This is the global reference that the
rest of the pipeline inherits.

### 3. Reproject the Clean Wide Master to Each Narrow Reference

For each narrower group `G`, plate solve both `W_clean` and `N_ref` with
distortion correction. Then create a cropped, resampled reference:

```text
W_G = reproject(W_clean -> geometry(N_ref))
```

Mathematically:

```text
W_G(x_N, y_N) = W_clean(Pix_W(Sky_N(x_N, y_N)))
```

This step resolves cross-rig optical distortion differences before LNC sees the
pair. Once `W_G` exists, `W_G` and `N_ref` should be in the same pixel geometry.

The pair-level primitive for this step is implemented by
`processing/lnc/scripts/lnc_platesolved_pair.py`. For one wide reference and one
narrow target, it validates or obtains plate-solved WCS, evaluates the composite
`Sky_N -> Pix_W` map with astropy WCS/SIP, writes the reprojected reference in the
target grid, and then invokes the existing registered LNC binary. Full
multi-group orchestration can call this primitive, but building the wide master
and batching over groups remain separate pipeline responsibilities.

### 4. Locally Normalize Each Narrow Sub Against the Wide Reference

For each sub `N_j` in group `G`, run LNC with:

```text
R = W_G
T = N_j
C = N_j_corr
```

If `N_j` is already in the `N_ref`/`W_G` geometry, the local relation is:

```text
W_G(x, y) ~= s_j(x, y) * N_j(x, y) + o_j(x, y)
```

and:

```text
N_j_corr(x, y) = s_j(x, y) * N_j(x, y) + o_j(x, y)
```

If `N_j` is not already in the `N_ref` geometry, use the existing unregistered
LNC convention. Let `H_j` map pixels in `N_j` to pixels in `W_G`/`N_ref`
geometry. Then the fitted relation is:

```text
W_G(p_R) ~= s_j(p_R) * N_j(H_j^-1 p_R) + o_j(p_R)
```

and the corrected sub remains in its target geometry:

```text
N_j_corr(p_T) = s_j(H_j p_T) * N_j(p_T) + o_j(H_j p_T)
```

This directly transfers the clean wide-field large-scale background solution
into every sub in the narrow group. It avoids the double indirection of first
correcting `N_ref` and then correcting the remaining subs to that corrected
reference.

For this wide-reference LNC pass, use conservative large-scale behavior:

- larger fitting windows than ordinary sub-to-sub LNC;
- larger grid spacing where appropriate;
- robust star and saturation masks;
- robust background estimator, likely trimmed median;
- enough minimum samples per grid node to avoid noisy fields;
- diagnostics for `scale_map`, `offset_map`, and valid-node coverage.

The intent is not to force high-frequency agreement between different optical
systems. The intent is to estimate a smooth local scale and offset relation
between the clean wide-field reference and each narrow sub.

### 5. Integrate the Corrected Narrow Subs

Stack the corrected subs:

```text
M_G = integrate({N_j_corr})
```

The resulting master should inherit:

- large-scale background consistency from `W_clean`;
- sub-to-sub photometric consistency because every sub is normalized to the same
  wide-field-derived reference;
- the native resolution and fine detail of the narrower rig.

### 6. Validate and Optionally Apply a Final Master-Level Correction

After integration, compare `M_G` against `W_clean` reprojected into `M_G`'s
geometry:

```text
W_M = reproject(W_clean -> geometry(M_G))
```

Inspect:

```text
Delta_M(x, y) = M_G(x, y) - k * W_M(x, y)
```

where `k` may be a robust global or per-channel scale estimate. If residual
large-scale gradients remain, a final master-level LNC or MSGC-style pass may be
useful. This should be optional, because the primary correction should already
have been applied directly to each contributing sub.

### Optional Fallback: Correct the Group Reference First

If direct cross-rig LNC from every sub to `W_G` proves unstable, use a two-stage
fallback:

```text
N_ref_corr = LNC(reference=W_G, target=N_ref)
N_j_corr = LNC(reference=N_ref_corr, target=N_j)
```

This fallback compares the wide reference to only one narrow frame, then uses
same-rig sub-to-reference LNC for the rest of the group. It may be useful when
cross-rig PSF, depth, sampling, or residual reprojection differences make direct
per-sub fitting too noisy. The tradeoff is that the wide-field correction is
propagated indirectly through `N_ref_corr` rather than fitted independently for
each sub.

## Why a New Pipeline Script Makes Sense

This should be a new orchestration pipeline rather than a small option inside
the existing group-stacking script because the dependency graph changes:

```text
wide-field group
  -> wide-field master
  -> cleaned wide-field master
  -> per-narrow-group reprojected wide references
  -> direct per-sub LNC to the wide-derived reference
  -> ordinary group stacking
```

The existing multi-user LNC stacker operates mostly independently per group. The
new pipeline introduces a cross-group dependency: narrower groups depend on the
successful construction and cleaning of the widest-field master.

Keeping this as a separate pipeline also makes it easier to review diagnostics:

- wide master quality;
- wide master background correction quality;
- plate solve and distortion solution quality;
- reprojection residuals;
- direct wide-reference LNC maps;
- final integrated master residuals.

## Important Assumptions

1. `W_clean` is a trustworthy large-scale representation of the sky for the
   relevant filter/channel.
2. Plate solving with SIP distortion produces accurate enough mappings for both
   the wide master and the narrow reference.
3. `W_G` and `N_ref` are placed in the same pixel geometry. Each sub `N_j` is
   either already in that geometry or has a reliable transform into it.
4. The local relation between `W_G` and each `N_j` is well approximated by a
   smooth affine field:

   ```text
   W_G ~= s_j * N_j + o_j
   ```

5. The LNC fitting windows and masks are large/robust enough that stars,
   sampling differences, PSF differences, and small structures do not dominate
   the direct wide-reference fit.

## Risks and Mitigations

### Incorrect Wide-Field Background Cleaning

If `W_clean` removes real large-scale nebulosity or leaves residual gradients,
those errors will propagate into every narrower group.

Mitigation: keep the wide-field cleaning conservative, preserve diagnostics, and
compare against independent references where possible.

### Distortion or WCS Errors

A poor SIP solution can create subtle mismatches between `W_G` and the narrow
subs. These mismatches may bias LNC scale/offset fields.

Mitigation: record plate-solve residuals, validate stars after reprojection, and
reject or fall back when residuals exceed a threshold.

### Overfitting Real Extended Structure

If LNC windows are too small or local scale varies too freely, the correction may
start matching differences in real structure, PSF, or depth rather than only
background and photometric scale.

Mitigation: use larger windows/grid spacing for the wide-reference correction
than for ordinary sub-to-sub LNC; inspect scale and offset maps.

### Direct Cross-Rig Fit Instability

Every narrow sub is compared directly to the wide-derived reference. This handles
per-sub gradient variability, but it also means cross-rig PSF, resolution, depth,
and residual reprojection differences enter every LNC fit.

Mitigation: use large windows, strong masks, robust trimming, and diagnostics. If
the direct fits are unstable, fall back to the two-stage reference-correction
workflow.

## Diagnostic Products

For review, each narrow group should retain:

- `W_G`: clean wide master reprojected to the narrow reference geometry.
- `N_ref`: original group reference.
- direct per-sub wide-reference `scale_map` products.
- direct per-sub wide-reference `offset_map` products.
- direct per-sub valid-node and sample diagnostics.
- corrected subs `N_j_corr`.
- final master `M_G`.
- optional residual comparison against `W_clean` reprojected to `M_G`.

## Summary

The proposed pipeline is:

```text
1. W = integrate(widest-field subs)
2. W_clean = clean_background(W)
3. For each narrower group G:
     a. W_G = reproject W_clean into geometry(N_ref)
     b. For each sub N_j:
          N_j_corr = LNC(reference=W_G, target=N_j)
     c. M_G = integrate({N_j_corr})
     d. Optionally validate or correct M_G against W_clean
```

The key idea is that `W_clean` provides the global observational truth, while
LNC provides the smooth local scale and offset fields needed to transfer that
truth directly into every narrower sub before integration.
