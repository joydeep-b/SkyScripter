#ifndef LNC_MAPPING_GRID_H
#define LNC_MAPPING_GRID_H

#include "lnc_fits.h"

#include <stdbool.h>

typedef struct {
  long target_width;
  long target_height;
  int spacing;
  int nx;
  int ny;
  float *x;
  float *y;
} LncMappingGrid;

bool lnc_load_mapping_grid(const char *x_path, const char *y_path, long target_width,
                           long target_height, int spacing, LncMappingGrid *grid);
bool lnc_lookup_mapping_grid(const LncMappingGrid *grid, double target_x, double target_y,
                             long reference_width, long reference_height,
                             double *reference_x, double *reference_y);
void lnc_free_mapping_grid(LncMappingGrid *grid);

#endif
