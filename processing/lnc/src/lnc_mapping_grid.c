#include "lnc_mapping_grid.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

bool lnc_load_mapping_grid(const char *x_path, const char *y_path, long target_width,
                           long target_height, int spacing, LncMappingGrid *grid) {
  memset(grid, 0, sizeof(*grid));
  Image x_image = lnc_read_fits_float(x_path);
  Image y_image = lnc_read_fits_float(y_path);
  int expected_nx = (int)(((target_width - 1) + spacing - 1) / spacing) + 1;
  int expected_ny = (int)(((target_height - 1) + spacing - 1) / spacing) + 1;
  if (x_image.width != y_image.width || x_image.height != y_image.height ||
      x_image.width != expected_nx || x_image.height != expected_ny) {
    fprintf(stderr,
            "Mapping-grid dimensions must match each other and target/spacing: "
            "got %ldx%ld and %ldx%ld, expected %dx%d\n",
            x_image.width, x_image.height, y_image.width, y_image.height,
            expected_nx, expected_ny);
    lnc_free_image(&x_image);
    lnc_free_image(&y_image);
    return false;
  }
  grid->target_width = target_width;
  grid->target_height = target_height;
  grid->spacing = spacing;
  grid->nx = expected_nx;
  grid->ny = expected_ny;
  grid->x = x_image.data;
  grid->y = y_image.data;
  return true;
}

static bool interpolation_indices(const LncMappingGrid *grid, double x, double y,
                                  int *gx0, int *gy0, int *gx1, int *gy1,
                                  double *tx, double *ty) {
  if (x < 0.0 || y < 0.0 || x > grid->target_width - 1 || y > grid->target_height - 1) {
    return false;
  }
  *gx0 = (int)floor(x / grid->spacing);
  *gy0 = (int)floor(y / grid->spacing);
  if (*gx0 >= grid->nx - 1) *gx0 = grid->nx - 1;
  if (*gy0 >= grid->ny - 1) *gy0 = grid->ny - 1;
  *gx1 = *gx0 + 1 < grid->nx ? *gx0 + 1 : *gx0;
  *gy1 = *gy0 + 1 < grid->ny ? *gy0 + 1 : *gy0;
  long x0 = (long)*gx0 * grid->spacing;
  long y0 = (long)*gy0 * grid->spacing;
  long x1 = (long)*gx1 * grid->spacing;
  long y1 = (long)*gy1 * grid->spacing;
  if (x0 >= grid->target_width) x0 = grid->target_width - 1;
  if (y0 >= grid->target_height) y0 = grid->target_height - 1;
  if (x1 >= grid->target_width) x1 = grid->target_width - 1;
  if (y1 >= grid->target_height) y1 = grid->target_height - 1;
  *tx = x1 == x0 ? 0.0 : (x - x0) / (double)(x1 - x0);
  *ty = y1 == y0 ? 0.0 : (y - y0) / (double)(y1 - y0);
  return true;
}

bool lnc_lookup_mapping_grid(const LncMappingGrid *grid, double target_x, double target_y,
                             long reference_width, long reference_height,
                             double *reference_x, double *reference_y) {
  int gx0, gy0, gx1, gy1;
  double tx, ty;
  if (!interpolation_indices(grid, target_x, target_y, &gx0, &gy0, &gx1, &gy1, &tx, &ty)) {
    return false;
  }
  size_t i00 = (size_t)gy0 * grid->nx + gx0;
  size_t i10 = (size_t)gy0 * grid->nx + gx1;
  size_t i01 = (size_t)gy1 * grid->nx + gx0;
  size_t i11 = (size_t)gy1 * grid->nx + gx1;
  float x00 = grid->x[i00], x10 = grid->x[i10], x01 = grid->x[i01], x11 = grid->x[i11];
  float y00 = grid->y[i00], y10 = grid->y[i10], y01 = grid->y[i01], y11 = grid->y[i11];
  if (!isfinite(x00) || !isfinite(x10) || !isfinite(x01) || !isfinite(x11) ||
      !isfinite(y00) || !isfinite(y10) || !isfinite(y01) || !isfinite(y11)) {
    return false;
  }
  *reference_x = (1.0 - ty) * ((1.0 - tx) * x00 + tx * x10) +
                 ty * ((1.0 - tx) * x01 + tx * x11);
  *reference_y = (1.0 - ty) * ((1.0 - tx) * y00 + tx * y10) +
                 ty * ((1.0 - tx) * y01 + tx * y11);
  return isfinite(*reference_x) && isfinite(*reference_y) &&
         *reference_x >= 0.0 && *reference_y >= 0.0 &&
         *reference_x <= reference_width - 1 && *reference_y <= reference_height - 1;
}

void lnc_free_mapping_grid(LncMappingGrid *grid) {
  if (!grid) return;
  free(grid->x);
  free(grid->y);
  memset(grid, 0, sizeof(*grid));
}
