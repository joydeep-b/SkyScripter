import pytest

from sky_scripter.cooler_setpoint import feasible_setpoints, select_setpoint

CAPS = {
  "min_setpoint": -30.0,
  "max_setpoint": 30.0,
  "max_delta_below_ambient": 35.0,
  "min_delta_below_ambient": 0.0,
}


def test_hot_ambient_only_zero_feasible():
  assert feasible_setpoints([-10.0, 0.0], 28.0, CAPS) == [0.0]
  assert select_setpoint([-10.0, 0.0], 28.0, CAPS) == 0.0


def test_mild_ambient_coldest_feasible():
  assert feasible_setpoints([-10.0, 0.0], 18.0, CAPS) == [-10.0, 0.0]
  assert select_setpoint([-10.0, 0.0], 18.0, CAPS) == -10.0


def test_min_delta_excludes_mild_setpoint():
  caps = dict(CAPS, min_delta_below_ambient=10.0)
  assert feasible_setpoints([-10.0, 0.0], 8.0, caps) == [-10.0]
  assert select_setpoint([-10.0, 0.0], 8.0, caps) == -10.0


def test_no_feasible_raises():
  with pytest.raises(ValueError, match="no feasible cooler setpoint"):
    select_setpoint([-10.0], 50.0, CAPS)


def test_respects_min_max_setpoint():
  caps = dict(CAPS, min_setpoint=-5.0)
  assert select_setpoint([-10.0, 0.0], 20.0, caps) == 0.0
