#ifndef LNC_BACKGROUND_H
#define LNC_BACKGROUND_H

#include "lnc_fits.h"
#include "lnc_grid.h"

typedef struct {
  int grid_spacing;
  int window_size;
  int min_samples;
  double trim_fraction;
} LncBackgroundParams;

/* Estimates independent masked, finite-pixel trimmed-median background nodes. */
int lnc_estimate_background_grid(const Image *image, const unsigned char *mask,
                                 const LncBackgroundParams *params, Grid *grid);
void lnc_render_background_grid(const Grid *grid, int spacing, long width, long height,
                                float *output);

#endif
