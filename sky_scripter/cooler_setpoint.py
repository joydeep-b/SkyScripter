"""Pick CCD cooler setpoint from configured candidates (all temperatures in °C)."""

from __future__ import annotations

_DEFAULT_CAPS = {
  "min_setpoint": -30.0,
  "max_setpoint": 30.0,
  "max_delta_below_ambient": 35.0,
  "min_delta_below_ambient": 0.0,
}


def _merged_caps(caps: dict | None) -> dict:
  merged = dict(_DEFAULT_CAPS)
  if caps:
    merged.update(caps)
  return merged


def feasible_setpoints(setpoints: list[float], ambient: float,
                       caps: dict | None = None) -> list[float]:
  c = _merged_caps(caps)
  lo = ambient - c["max_delta_below_ambient"]
  hi = ambient - c["min_delta_below_ambient"]
  out = []
  for t in setpoints:
    if c["min_setpoint"] <= t <= c["max_setpoint"] and lo <= t <= hi:
      out.append(t)
  return sorted(out)


def select_setpoint(setpoints: list[float], ambient: float,
                    caps: dict | None = None) -> float:
  feasible = feasible_setpoints(setpoints, ambient, caps)
  if not feasible:
    c = _merged_caps(caps)
    raise ValueError(
      f"no feasible cooler setpoint for ambient {ambient:.1f}°C "
      f"among {setpoints} with capabilities {c}")
  return min(feasible)


def resolve_cooler_setpoint(cfg, focuser, logger) -> float:
  from sky_scripter.util import print_and_log

  setpoints = cfg.get("cooler", "setpoints", default=[-10.0, 0.0])
  caps = cfg.get("cooler", "capabilities", default={})
  source = cfg.get("cooler", "ambient_source", default="focuser")
  if source != "focuser":
    raise ValueError(f"unsupported cooler.ambient_source: {source!r}")
  try:
    ambient = focuser.get_ambient_temperature()
  except Exception as exc:
    target = max(setpoints)
    logger.log("cooler", "setpoint_ambient_failed",
               error=str(exc), target=target, setpoints=setpoints)
    print_and_log(
      f"Could not read ambient temperature ({exc}); using warmest setpoint {target}°C")
    return target
  target = select_setpoint(setpoints, ambient, caps)
  logger.log("cooler", "setpoint_selected",
             ambient=ambient, target=target, setpoints=setpoints)
  return target
