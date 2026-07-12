#include "lnc_background.h"
#include "lnc_common.h"
#include "lnc_fits.h"
#include "lnc_grid.h"
#include "lnc_mapping_grid.h"

#include <errno.h>
#include <math.h>
#include <omp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>

typedef struct {
  const char *reference_path;
  const char *target_path;
  const char *reference_mask_path;
  const char *target_mask_path;
  const char *map_x_path;
  const char *map_y_path;
  const char *output_path;
  const char *diag_dir;
  const char *report_path;
  double global_scale;
  int reference_grid_spacing;
  int reference_window_size;
  int target_grid_spacing;
  int target_window_size;
  int min_samples;
  double trim_fraction;
  int smooth_passes;
  double min_valid_fraction;
  double min_mapped_fraction;
  int map_spacing;
  int threads;
} Options;

static Options default_options(void) {
  Options options = {0};
  options.global_scale = 1.0;
  options.reference_grid_spacing = 128;
  options.reference_window_size = 256;
  options.target_grid_spacing = 128;
  options.target_window_size = 256;
  options.min_samples = 2000;
  options.trim_fraction = 0.10;
  options.smooth_passes = 2;
  options.min_valid_fraction = 0.30;
  options.min_mapped_fraction = 0.30;
  options.map_spacing = 128;
  return options;
}

static void usage(FILE *stream, const char *program) {
  fprintf(stream,
          "Usage: %s [options] reference.fit target.fit reference_mask.fit target_mask.fit "
          "map_x.fit map_y.fit output.fit\n\n"
          "Options:\n"
          "  --global-scale F             fixed target-to-reference star scale (default 1)\n"
          "  --reference-grid-spacing N   reference background grid spacing (default 128)\n"
          "  --reference-window-size N    reference background window diameter (default 256)\n"
          "  --target-grid-spacing N      target background grid spacing (default 128)\n"
          "  --target-window-size N       target background window diameter (default 256)\n"
          "  --min-samples N              minimum finite, unmasked samples per node (default 2000)\n"
          "  --trim-fraction F            trim from each tail before median (default 0.10)\n"
          "  --smooth-passes N            3x3 smoothing passes (default 2)\n"
          "  --min-valid-fraction F       required native-grid valid fraction (default 0.30)\n"
          "  --min-mapped-fraction F      required target mapped coverage (default 0.30)\n"
          "  --map-spacing N              target mapping-control spacing (default 128)\n"
          "  --diag-dir DIR               write background and mapping diagnostics\n"
          "  --report PATH                write JSON execution report\n"
          "  --threads N                  OpenMP worker threads\n"
          "  -h, --help                   show this help\n",
          program);
}

static int parse_nonnegative_int(const char *value, const char *name) {
  char *end = NULL;
  errno = 0;
  long parsed = strtol(value, &end, 10);
  if (errno || end == value || *end != '\0' || parsed < 0 || parsed > 2147483647L) {
    fprintf(stderr, "Invalid %s: %s\n", name, value);
    exit(2);
  }
  return (int)parsed;
}

static Options parse_options(int argc, char **argv) {
  Options options = default_options();
  const char *positionals[7] = {0};
  int positional_count = 0;
  for (int i = 1; i < argc; ++i) {
    const char *arg = argv[i];
    if (!strcmp(arg, "-h") || !strcmp(arg, "--help")) {
      usage(stdout, argv[0]);
      exit(0);
    } else if (!strcmp(arg, "--global-scale") && i + 1 < argc) {
      options.global_scale = lnc_parse_double_arg(argv[++i], arg);
    } else if (!strcmp(arg, "--reference-grid-spacing") && i + 1 < argc) {
      options.reference_grid_spacing = lnc_parse_int_arg(argv[++i], arg);
    } else if (!strcmp(arg, "--reference-window-size") && i + 1 < argc) {
      options.reference_window_size = lnc_parse_int_arg(argv[++i], arg);
    } else if (!strcmp(arg, "--target-grid-spacing") && i + 1 < argc) {
      options.target_grid_spacing = lnc_parse_int_arg(argv[++i], arg);
    } else if (!strcmp(arg, "--target-window-size") && i + 1 < argc) {
      options.target_window_size = lnc_parse_int_arg(argv[++i], arg);
    } else if (!strcmp(arg, "--min-samples") && i + 1 < argc) {
      options.min_samples = lnc_parse_int_arg(argv[++i], arg);
    } else if (!strcmp(arg, "--trim-fraction") && i + 1 < argc) {
      options.trim_fraction = lnc_parse_double_arg(argv[++i], arg);
    } else if (!strcmp(arg, "--smooth-passes") && i + 1 < argc) {
      options.smooth_passes = parse_nonnegative_int(argv[++i], arg);
    } else if (!strcmp(arg, "--min-valid-fraction") && i + 1 < argc) {
      options.min_valid_fraction = lnc_parse_double_arg(argv[++i], arg);
    } else if (!strcmp(arg, "--min-mapped-fraction") && i + 1 < argc) {
      options.min_mapped_fraction = lnc_parse_double_arg(argv[++i], arg);
    } else if (!strcmp(arg, "--map-spacing") && i + 1 < argc) {
      options.map_spacing = lnc_parse_int_arg(argv[++i], arg);
    } else if (!strcmp(arg, "--diag-dir") && i + 1 < argc) {
      options.diag_dir = argv[++i];
    } else if (!strcmp(arg, "--report") && i + 1 < argc) {
      options.report_path = argv[++i];
    } else if (!strcmp(arg, "--threads") && i + 1 < argc) {
      options.threads = lnc_parse_int_arg(argv[++i], arg);
    } else if (arg[0] == '-') {
      fprintf(stderr, "Unknown or incomplete option: %s\n", arg);
      usage(stderr, argv[0]);
      exit(2);
    } else if (positional_count < 7) {
      positionals[positional_count++] = arg;
    } else {
      fprintf(stderr, "Too many positional arguments\n");
      exit(2);
    }
  }
  if (positional_count != 7 || options.global_scale <= 0.0 ||
      options.trim_fraction < 0.0 || options.trim_fraction >= 0.45 ||
      options.min_valid_fraction <= 0.0 || options.min_valid_fraction > 1.0 ||
      options.min_mapped_fraction <= 0.0 || options.min_mapped_fraction > 1.0) {
    usage(stderr, argv[0]);
    exit(2);
  }
  options.reference_path = positionals[0];
  options.target_path = positionals[1];
  options.reference_mask_path = positionals[2];
  options.target_mask_path = positionals[3];
  options.map_x_path = positionals[4];
  options.map_y_path = positionals[5];
  options.output_path = positionals[6];
  return options;
}

static int ensure_directory(const char *path) {
  char buffer[4096];
  snprintf(buffer, sizeof(buffer), "%s", path);
  for (char *cursor = buffer + 1; *cursor; ++cursor) {
    if (*cursor == '/') {
      *cursor = '\0';
      if (mkdir(buffer, 0775) && errno != EEXIST) return -1;
      *cursor = '/';
    }
  }
  return mkdir(buffer, 0775) && errno != EEXIST ? -1 : 0;
}

static void write_diagnostic(const char *directory, const char *name, long width, long height,
                             const float *values) {
  char *path = lnc_join_path(directory, name);
  lnc_write_fits_float(path, width, height, values);
  free(path);
}

static long count_masked(const unsigned char *mask, long pixels) {
  long count = 0;
  if (!mask) return 0;
#pragma omp parallel for reduction(+:count)
  for (long index = 0; index < pixels; ++index) {
    if (mask[index]) count++;
  }
  return count;
}

static void write_report(const Options *options, const Image *reference, const Image *target,
                         const Grid *reference_grid, const Grid *target_grid,
                         const Grid *corrected_grid, int reference_valid, int target_valid,
                         int corrected_valid, long mapped_pixels, const double *timings,
                         double elapsed) {
  if (!options->report_path) return;
  FILE *report = fopen(options->report_path, "w");
  if (!report) {
    fprintf(stderr, "Could not write report %s: %s\n", options->report_path, strerror(errno));
    exit(1);
  }
  long target_pixels = target->width * target->height;
  fprintf(report,
          "{\n"
          "  \"photometric_model\": \"star-scale-additive\",\n"
          "  \"geometry\": \"wcs-sip\",\n"
          "  \"global_scale\": %.17g,\n"
          "  \"reference_dimensions\": [%ld, %ld],\n"
          "  \"target_dimensions\": [%ld, %ld],\n"
          "  \"reference_grid\": {\"spacing\": %d, \"window_size\": %d, \"nodes\": [%d, %d], \"valid_nodes\": %d, \"valid_fraction\": %.9g},\n"
          "  \"target_grid\": {\"spacing\": %d, \"window_size\": %d, \"nodes\": [%d, %d], \"valid_nodes\": %d, \"valid_fraction\": %.9g},\n"
          "  \"corrected_target_grid\": {\"spacing\": %d, \"window_size\": %d, \"nodes\": [%d, %d], \"valid_nodes\": %d, \"valid_fraction\": %.9g},\n"
          "  \"mapping\": {\"spacing\": %d, \"mapped_pixels\": %ld, \"total_pixels\": %ld, \"mapped_fraction\": %.9g},\n"
          "  \"params\": {\"min_samples\": %d, \"trim_fraction\": %.9g, \"smooth_passes\": %d, \"min_valid_fraction\": %.9g, \"min_mapped_fraction\": %.9g},\n"
          "  \"stage_timings_seconds\": {\"read_inputs\": %.6f, \"load_mapping\": %.6f, \"reference_background\": %.6f, \"target_background\": %.6f, \"smooth_backgrounds\": %.6f, \"render_and_correct\": %.6f, \"corrected_background_validation\": %.6f, \"write_output\": %.6f, \"write_diagnostics\": %.6f},\n"
          "  \"timing_seconds\": %.6f,\n"
          "  \"openmp_threads\": %d\n"
          "}\n",
          options->global_scale, reference->width, reference->height, target->width, target->height,
          options->reference_grid_spacing, options->reference_window_size,
          reference_grid->nx, reference_grid->ny, reference_valid,
          (double)reference_valid / (reference_grid->nx * reference_grid->ny),
          options->target_grid_spacing, options->target_window_size,
          target_grid->nx, target_grid->ny, target_valid,
          (double)target_valid / (target_grid->nx * target_grid->ny),
          options->target_grid_spacing, options->target_window_size,
          corrected_grid->nx, corrected_grid->ny, corrected_valid,
          (double)corrected_valid / (corrected_grid->nx * corrected_grid->ny),
          options->map_spacing, mapped_pixels, target_pixels, (double)mapped_pixels / target_pixels,
          options->min_samples, options->trim_fraction, options->smooth_passes,
          options->min_valid_fraction, options->min_mapped_fraction,
          timings[0], timings[1], timings[2], timings[3], timings[4], timings[5],
          timings[6], timings[7], timings[8], elapsed, omp_get_max_threads());
  fclose(report);
}

int main(int argc, char **argv) {
  double start = lnc_now_seconds();
  double timings[9] = {0};
  Options options = parse_options(argc, argv);
  if (options.threads) omp_set_num_threads(options.threads);
  double stage_start = lnc_now_seconds();
  Image reference = lnc_read_fits_float(options.reference_path);
  Image target = lnc_read_fits_float(options.target_path);
  unsigned char *reference_mask = lnc_read_mask_fits(options.reference_mask_path,
                                                     reference.width, reference.height);
  unsigned char *target_mask = lnc_read_mask_fits(options.target_mask_path,
                                                  target.width, target.height);
  timings[0] = lnc_now_seconds() - stage_start;
  stage_start = lnc_now_seconds();
  LncMappingGrid mapping;
  if (!lnc_load_mapping_grid(options.map_x_path, options.map_y_path, target.width, target.height,
                             options.map_spacing, &mapping)) return 1;
  timings[1] = lnc_now_seconds() - stage_start;

  LncBackgroundParams reference_params = {options.reference_grid_spacing,
                                          options.reference_window_size,
                                          options.min_samples, options.trim_fraction};
  LncBackgroundParams target_params = {options.target_grid_spacing, options.target_window_size,
                                       options.min_samples, options.trim_fraction};
  Grid reference_grid = lnc_create_grid(reference.width, reference.height,
                                        options.reference_grid_spacing);
  Grid target_grid = lnc_create_grid(target.width, target.height, options.target_grid_spacing);
  stage_start = lnc_now_seconds();
  int reference_valid = lnc_estimate_background_grid(&reference, reference_mask,
                                                     &reference_params, &reference_grid);
  timings[2] = lnc_now_seconds() - stage_start;
  stage_start = lnc_now_seconds();
  int target_valid = lnc_estimate_background_grid(&target, target_mask, &target_params, &target_grid);
  timings[3] = lnc_now_seconds() - stage_start;
  double reference_fraction = (double)reference_valid / (reference_grid.nx * reference_grid.ny);
  double target_fraction = (double)target_valid / (target_grid.nx * target_grid.ny);
  if (reference_fraction < options.min_valid_fraction || target_fraction < options.min_valid_fraction) {
    fprintf(stderr, "Insufficient native background coverage: reference %.3f, target %.3f\n",
            reference_fraction, target_fraction);
    return 1;
  }
  stage_start = lnc_now_seconds();
  lnc_fill_missing_grid(&reference_grid);
  lnc_fill_missing_grid(&target_grid);
  lnc_smooth_grid(&reference_grid, options.smooth_passes);
  lnc_smooth_grid(&target_grid, options.smooth_passes);
  timings[4] = lnc_now_seconds() - stage_start;

  long reference_pixels = reference.width * reference.height;
  long target_pixels = target.width * target.height;
  float *reference_native = lnc_checked_malloc((size_t)reference_pixels * sizeof(float));
  float *target_native = lnc_checked_malloc((size_t)target_pixels * sizeof(float));
  float *reference_mapped = lnc_checked_malloc((size_t)target_pixels * sizeof(float));
  float *scaled_target = lnc_checked_malloc((size_t)target_pixels * sizeof(float));
  float *offset = lnc_checked_malloc((size_t)target_pixels * sizeof(float));
  float *validity = lnc_checked_malloc((size_t)target_pixels * sizeof(float));
  float *corrected = lnc_checked_malloc((size_t)target_pixels * sizeof(float));
  stage_start = lnc_now_seconds();
  lnc_render_background_grid(&reference_grid, options.reference_grid_spacing, reference.width,
                             reference.height, reference_native);
  lnc_render_background_grid(&target_grid, options.target_grid_spacing, target.width,
                             target.height, target_native);

  long mapped_pixels = 0;
#pragma omp parallel for reduction(+:mapped_pixels)
  for (long y = 0; y < target.height; ++y) {
    for (long x = 0; x < target.width; ++x) {
      long index = y * target.width + x;
      double rx, ry;
      float ref_background = NAN;
      float target_background = target_native[index];
      int mapped = lnc_lookup_mapping_grid(&mapping, x, y, reference.width, reference.height,
                                           &rx, &ry) &&
                   lnc_bilinear_grid_value(reference_grid.ref_bg, &reference_grid,
                                           options.reference_grid_spacing, rx, ry,
                                           reference.width, reference.height, &ref_background) &&
                   isfinite(ref_background) && isfinite(target_background);
      validity[index] = mapped ? 1.0f : 0.0f;
      reference_mapped[index] = mapped ? ref_background : NAN;
      scaled_target[index] = isfinite(target_background)
                               ? (float)(options.global_scale * target_background) : NAN;
      offset[index] = mapped ? ref_background - scaled_target[index] : NAN;
      float pixel = target.data[index];
      corrected[index] = isfinite(pixel)
                           ? (float)(options.global_scale * pixel + (mapped ? offset[index] : 0.0f))
                           : pixel;
      if (mapped) mapped_pixels++;
    }
  }
  double mapped_fraction = (double)mapped_pixels / target_pixels;
  if (mapped_fraction < options.min_mapped_fraction) {
    fprintf(stderr, "Insufficient mapped coverage: %ld/%ld (%.3f)\n",
            mapped_pixels, target_pixels, mapped_fraction);
    return 1;
  }
  timings[5] = lnc_now_seconds() - stage_start;

  /*
   * Re-estimate the corrected target independently.  This intentionally does
   * not reuse the pre-correction target grid or offset field: it measures the
   * output image with the same native, masked robust estimator used for an
   * input background.  The resulting field is compared with the mapped
   * reference by the Python diagnostics.
   */
  Grid corrected_grid = lnc_create_grid(target.width, target.height, options.target_grid_spacing);
  Image corrected_image = {target.width, target.height, corrected};
  stage_start = lnc_now_seconds();
  int corrected_valid = lnc_estimate_background_grid(&corrected_image, target_mask,
                                                      &target_params, &corrected_grid);
  lnc_fill_missing_grid(&corrected_grid);
  lnc_smooth_grid(&corrected_grid, options.smooth_passes);
  float *corrected_background = lnc_checked_malloc((size_t)target_pixels * sizeof(float));
  lnc_render_background_grid(&corrected_grid, options.target_grid_spacing, target.width,
                             target.height, corrected_background);
  timings[6] = lnc_now_seconds() - stage_start;

  LncFitsMetadata metadata = {
      .version = "3-platesolved-ssa",
      .mode = "platesolved-ssa-pair",
      .output_format = "float32-raw",
      .value_scale = "adu",
      .background_estimator = "trimmed-median",
      .photometric_model = "star-scale-additive",
      .geometry = "wcs-sip",
      .reference_path = options.reference_path,
      .target_path = options.target_path,
      .report_path = options.report_path,
      .sequence_index = -1,
      .grid_spacing = options.target_grid_spacing,
      .window_size = options.target_window_size,
      .min_samples = options.min_samples,
      .smooth_passes = options.smooth_passes,
      .trim_fraction = options.trim_fraction,
      .global_scale = options.global_scale,
      .min_valid_fraction = options.min_valid_fraction,
      .ref_masked_pixels = count_masked(reference_mask, reference_pixels),
      .target_masked_pixels = count_masked(target_mask, target_pixels),
  };
  stage_start = lnc_now_seconds();
  lnc_write_science_fits_float(options.output_path, options.target_path, target.width,
                               target.height, corrected, &metadata);
  timings[7] = lnc_now_seconds() - stage_start;
  if (options.diag_dir) {
    stage_start = lnc_now_seconds();
    if (ensure_directory(options.diag_dir)) {
      fprintf(stderr, "Could not create diagnostic directory %s\n", options.diag_dir);
      return 1;
    }
    write_diagnostic(options.diag_dir, "reference_background_native.fits", reference.width,
                     reference.height, reference_native);
    write_diagnostic(options.diag_dir, "target_background_native.fits", target.width,
                     target.height, target_native);
    write_diagnostic(options.diag_dir, "reference_background_mapped.fits", target.width,
                     target.height, reference_mapped);
    write_diagnostic(options.diag_dir, "scaled_target_background.fits", target.width,
                     target.height, scaled_target);
    write_diagnostic(options.diag_dir, "offset_map.fits", target.width, target.height, offset);
    write_diagnostic(options.diag_dir, "corrected_target_background_native.fits", target.width,
                     target.height, corrected_background);
    write_diagnostic(options.diag_dir, "mapping_validity.fits", target.width, target.height, validity);
    timings[8] = lnc_now_seconds() - stage_start;
  }
  write_report(&options, &reference, &target, &reference_grid, &target_grid, &corrected_grid,
               reference_valid, target_valid, corrected_valid, mapped_pixels, timings,
               lnc_now_seconds() - start);
  free(reference_native); free(target_native); free(reference_mapped); free(scaled_target);
  free(offset); free(validity); free(corrected); free(corrected_background);
  lnc_free_grid(&reference_grid); lnc_free_grid(&target_grid); lnc_free_grid(&corrected_grid);
  lnc_free_mapping_grid(&mapping);
  free(reference_mask); free(target_mask);
  lnc_free_image(&reference); lnc_free_image(&target);
  return 0;
}
