#include "lnc_background.h"

#include "lnc_common.h"

#include <math.h>
#include <omp.h>
#include <stdlib.h>

static int compare_float(const void *left, const void *right) {
  float a = *(const float *)left;
  float b = *(const float *)right;
  return (a > b) - (a < b);
}

static int estimate_node(const Image *image, const unsigned char *mask, long cx, long cy,
                         const LncBackgroundParams *params, float *background) {
  int radius = params->window_size / 2;
  long x0 = cx - radius < 0 ? 0 : cx - radius;
  long y0 = cy - radius < 0 ? 0 : cy - radius;
  long x1 = cx + radius >= image->width ? image->width - 1 : cx + radius;
  long y1 = cy + radius >= image->height ? image->height - 1 : cy + radius;
  long capacity = (x1 - x0 + 1) * (y1 - y0 + 1);
  float *samples = (float *)lnc_checked_malloc((size_t)capacity * sizeof(float));
  int count = 0;
  double radius_squared = (double)radius * (double)radius;

  for (long y = y0; y <= y1; ++y) {
    for (long x = x0; x <= x1; ++x) {
      double dx = (double)x - (double)cx;
      double dy = (double)y - (double)cy;
      long index = y * image->width + x;
      if (dx * dx + dy * dy > radius_squared || (mask && mask[index])) continue;
      if (isfinite(image->data[index])) samples[count++] = image->data[index];
    }
  }
  if (count < params->min_samples) {
    free(samples);
    return 0;
  }

  qsort(samples, (size_t)count, sizeof(float), compare_float);
  int trim = (int)floor((double)count * params->trim_fraction);
  int kept = count - 2 * trim;
  if (kept < params->min_samples / 2 || kept < 1) {
    free(samples);
    return 0;
  }
  int middle = trim + kept / 2;
  *background = (kept & 1) ? samples[middle]
                            : 0.5f * (samples[middle - 1] + samples[middle]);
  free(samples);
  return isfinite(*background);
}

int lnc_estimate_background_grid(const Image *image, const unsigned char *mask,
                                 const LncBackgroundParams *params, Grid *grid) {
  int valid_count = 0;
#pragma omp parallel for collapse(2) reduction(+:valid_count) schedule(dynamic)
  for (int gy = 0; gy < grid->ny; ++gy) {
    for (int gx = 0; gx < grid->nx; ++gx) {
      size_t index = (size_t)gy * (size_t)grid->nx + (size_t)gx;
      long cx = (long)gx * params->grid_spacing;
      long cy = (long)gy * params->grid_spacing;
      if (cx >= image->width) cx = image->width - 1;
      if (cy >= image->height) cy = image->height - 1;
      float background = NAN;
      if (estimate_node(image, mask, cx, cy, params, &background)) {
        grid->ref_bg[index] = background;
        grid->valid[index] = 1;
        valid_count++;
      }
    }
  }
  return valid_count;
}

void lnc_render_background_grid(const Grid *grid, int spacing, long width, long height,
                                float *output) {
#pragma omp parallel for
  for (long y = 0; y < height; ++y) {
    for (long x = 0; x < width; ++x) {
      float value = NAN;
      if (lnc_bilinear_grid_value(grid->ref_bg, grid, spacing, (double)x, (double)y,
                                  width, height, &value)) {
        output[y * width + x] = value;
      } else {
        output[y * width + x] = NAN;
      }
    }
  }
}
