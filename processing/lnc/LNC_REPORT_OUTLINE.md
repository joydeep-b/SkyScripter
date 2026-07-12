Explain why LNC is important: to ensure that per-pixel rejection can work accurately

Scope: LNC runs only among subs within a single (rig, filter) group — not across rigs, not across filters. So all differences are sub-to-sub on the same optics/sensor.

What are the effects we are compensating for?
  - Multiplicative (one global scale per sub): atmospheric transparency, airmass/extinction, thin cirrus/haze, and exposure-time/gain differences between subs.
  - Additive (smooth, large-scale field): light-pollution glow (worse near the horizon), moonlight, airglow/zodiacal/twilight sky brightness.

What are we NOT compensating for? Clouds (time-varying, non-uniform attenuation), seeing/PSF differences (left to frame selection + wfwhm weighting), spectral/color mismatch (broadband per-filter scale), and transient artifacts (satellites, cosmic rays, hot pixels — left to calibration + pixel rejection).

Key modeling idea: the two effects live at different spatial scales, so we model and measure them differently.
  - Multiplicative term is ~uniform across the (narrow) FOV -> one global per-sub scale g, measured from stars.
  - Additive term varies across the FOV -> a smooth, low-frequency field O(x,y), measured from the background.
  The split is also what lets each term be measured from the signal that is insensitive to the other (stars vs. background) — justified quantitatively below.

Examples and qualitative and empirical evidence of the model and its uses
   a. Show two subs, one of which is a good, clean sub with very little gradient (the reference frame), presumably because it was taken when the target was at high altitude, and one with noticeable additive light gradients (the target frame), presumably because it was taken when the target was near the horizon.
   b. Show the LNC-corrected version of the target frame

Provide an overview of the mathematical model that formalizes the principle above (R ≈ g·T + O), state the assumptions precisely (e.g., O is low-frequency/large-scale, g is a single scalar), and give the interpolation math. Assume the images are already registered for now; we actually correct unregistered images, but defer that detail until later.

Compare to a local-linear alternative that replaces the single global g with a spatially-varying scale field S(x,y) (R ≈ S·T + O): the single global scale is more robust and avoids overfitting the multiplicative term, while a spatially-varying S can additionally absorb spatially-varying multiplicative effects (e.g., residual flat/vignetting mismatch) at the cost of overfitting on sparse overlap.

Justify the parts of the model quantitatively. 
   a. Show the stellar flux of the target wrt the ref, using the line-plot that the test script produces.
   b. Since our model assumes additive light gradients, show how we extract stellar flux by drawing a profile diagram around one star and perform local background subtraction so that it is unaffected by additive light pollution at the large scale.

Explain the algorithm, with examples:
1. How is the stellar scale g calculated?
   - Detect stars in the reference and target (findstar); match one-to-one by nearest neighbor within a radius.
   - Aperture photometry with local-annulus background subtraction in each native frame (so flux is insensitive to the additive gradient).
   - Reject saturated / edge / low-SNR / low-flux / crowded / non-finite stars.
   - Robust fit of the target/reference flux ratio via iterative MAD clipping in log-ratio space; g = 1 / median(F_T / F_R).
   - Fail closed: if support / R^2 / SNR thresholds aren't met, the sub is dropped rather than guessed.
2. How is the additive field O calculated?
   - On a grid (in reference coords), densely sample paired ref/target pixels per node; trimmed local fit -> O_ij = B_R - g·B_T.
   - Fill invalid nodes from valid 8-neighbors; smooth with a weighted 3×3 stencil.
   - Look up O per pixel: bilinear inside the reference frame, inverse-distance-weighted extrapolation outside.

So far, we've assumed that the images are registered. Now, let's relax the assumption. Update the math using the registration homographies, and explain how things are done.