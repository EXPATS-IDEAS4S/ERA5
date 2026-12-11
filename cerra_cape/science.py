"""CERRA hybrid pressure and mixed-layer CAPE/CIN calculations."""

import csv
import logging
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import xarray as xr
from metpy.calc import dewpoint_from_specific_humidity, mixed_layer_cape_cin
from metpy.units import units

LOG = logging.getLogger(__name__)


def coefficients():
    path = Path(__file__).with_name("cerra_half_levels.csv")
    with path.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    if [int(row["half_level"]) for row in rows] != list(range(107)):
        raise ValueError("Invalid CERRA half-level coefficient table")
    a = np.array([float(row["a_pa"]) for row in rows])
    b = np.array([float(row["b"]) for row in rows])
    return (a[:-1] + a[1:]) / 2, (b[:-1] + b[1:]) / 2


def _find_variable(dataset, names, standard_name):
    matches = [name for name, var in dataset.data_vars.items()
               if name in names or var.attrs.get("standard_name") == standard_name]
    if len(matches) != 1:
        raise ValueError(f"Expected one {standard_name} variable, found {matches}")
    return dataset[matches[0]]


def _check_time(dataset, expected_time):
    for name in ("valid_time", "time"):
        if name in dataset.coords:
            times = np.asarray(dataset[name].values).reshape(-1).astype("datetime64[s]")
            if len(times) != 1 or times[0] != np.datetime64(expected_time, "s"):
                raise ValueError(f"Unexpected {name} in data: {times}; expected {expected_time}")
            return
    raise ValueError("CERRA data has no identifiable valid time")


def _lat_lon(dataset):
    lat = next((dataset[n] for n in ("latitude", "lat") if n in dataset), None)
    lon = next((dataset[n] for n in ("longitude", "lon") if n in dataset), None)
    if lat is None or lon is None:
        raise ValueError("CERRA data lacks latitude/longitude coordinates")
    lat, lon = xr.broadcast(lat.squeeze(drop=True), lon.squeeze(drop=True))
    if lat.ndim != 2 or lon.dims != lat.dims:
        raise ValueError("Expected a two-dimensional geographical grid")
    return lat, lon


def _units(variable, allowed):
    value = variable.attrs.get("units", "").lower().replace(" ", "")
    if value not in allowed:
        raise ValueError(f"Unexpected units for {variable.name}: {value!r}")


def prepare_profiles(model, surface, expected_time, bounds):
    """Validate and crop one pair of full-domain CDS datasets."""
    _check_time(model, expected_time)
    _check_time(surface, expected_time)
    t = _find_variable(model, {"t", "temperature"}, "air_temperature")
    q = _find_variable(model, {"q", "specific_humidity"}, "specific_humidity")
    sp = _find_variable(surface, {"sp", "surface_pressure"}, "surface_air_pressure")
    _units(t, {"k", "kelvin"})
    _units(q, {"kgkg-1", "kg/kg", "1", "kgkg**-1"})
    _units(sp, {"pa", "pascal", "pascals"})
    level = next((name for name in ("model_level", "level", "hybrid", "hybrid_level")
                  if name in t.dims), None)
    if level is None:
        raise ValueError(f"Cannot identify model level dimension in {t.dims}")
    t = t.squeeze(drop=True)
    q = q.squeeze(drop=True)
    sp = sp.squeeze(drop=True)
    t, q = xr.align(t, q, join="exact")
    if not np.array_equal(np.sort(t[level].values), np.arange(1, 107)):
        raise ValueError("Expected all 106 CERRA model levels numbered 1–106")
    t = t.sortby(level, ascending=False)
    q = q.sel({level: t[level]})
    lat, lon = _lat_lon(model)
    slat, slon = _lat_lon(surface)
    if lat.dims != slat.dims or lat.shape != slat.shape:
        raise ValueError("Model and surface grids differ")
    if not (np.allclose(lat.values, slat.values, atol=1e-5, rtol=0)
            and np.allclose(lon.values, slon.values, atol=1e-5, rtol=0)):
        raise ValueError("Model and surface grid coordinates differ")
    horizontal = lat.dims
    if set(t.dims) != {level, *horizontal} or set(q.dims) != {level, *horizontal}:
        raise ValueError("Unexpected model data dimensions")
    if set(sp.dims) != set(horizontal):
        raise ValueError("Unexpected surface pressure dimensions")
    t, q, sp, lat, lon = xr.align(t, q, sp, lat, lon, join="exact")
    north, west, south, east = bounds
    mask = ((lat.values >= south) & (lat.values <= north)
            & (lon.values >= west) & (lon.values <= east))
    positions = np.where(mask)
    if not positions[0].size:
        raise ValueError("Requested area contains no CERRA grid points")
    slices = {dim: slice(int(indices.min()), int(indices.max()) + 1)
              for dim, indices in zip(horizontal, positions)}
    cropped_mask = mask[slices[horizontal[0]], slices[horizontal[1]]]
    return (
        t.isel(slices).transpose(level, *horizontal).values,
        q.isel(slices).transpose(level, *horizontal).values,
        sp.isel(slices).transpose(*horizontal).values,
        lat.isel(slices).reset_coords(drop=True),
        lon.isel(slices).reset_coords(drop=True),
        cropped_mask,
    )


def _calculate_block(args):
    temperature, humidity, pressure = args
    result = np.full((2, temperature.shape[1]), np.nan, dtype=np.float32)
    supersaturated = 0
    for col in range(temperature.shape[1]):
        p = pressure[:, col]
        t = temperature[:, col]
        q = humidity[:, col]
        if not (np.isfinite(p).all() and np.isfinite(t).all() and np.isfinite(q).all()
                and (p > 0).all() and (np.diff(p) < 0).all()
                and (t > 0).all() and (q >= 0).all() and (q < 1).all()):
            raise ValueError(f"Invalid thermodynamic profile at block column {col}")
        # A tiny positive lower bound permits the dewpoint calculation for dry levels.
        dewpoint = dewpoint_from_specific_humidity(
            p * units.pascal, np.maximum(q, 1e-12) * units.dimensionless)
        supersaturated += int(np.count_nonzero(dewpoint.to("K").magnitude > t))
        dewpoint = np.minimum(dewpoint.to("K").magnitude, t) * units.kelvin
        cape, cin = mixed_layer_cape_cin(
            p * units.pascal, t * units.kelvin, dewpoint, depth=50 * units.hPa
        )
        result[:, col] = [cape.to("J/kg").magnitude, cin.to("J/kg").magnitude]
        if not np.isfinite(result[:, col]).all():
            raise ValueError(f"Non-finite CAPE/CIN at block column {col}")
    return result, supersaturated


def calculate(temperature, humidity, surface_pressure, mask, workers=1, block_size=128):
    if temperature.shape != humidity.shape or temperature.shape[0] != 106:
        raise ValueError("Expected matching temperature and humidity on 106 levels")
    if temperature.shape[1:] != surface_pressure.shape or mask.shape != surface_pressure.shape:
        raise ValueError("Profile, surface pressure, and mask grids differ")
    a, b = coefficients()
    indices = np.flatnonzero(mask.ravel())
    if not indices.size:
        raise ValueError("No grid points to process")
    flat_t = temperature.reshape(106, -1)[:, indices]
    flat_q = humidity.reshape(106, -1)[:, indices]
    flat_sp = surface_pressure.ravel()[indices]
    if not np.isfinite(flat_sp).all() or (flat_sp < 30000).any() or (flat_sp > 110000).any():
        raise ValueError("Invalid surface pressure in selected domain")
    p = a[::-1, None] + b[::-1, None] * flat_sp[None, :]
    blocks = [(flat_t[:, i:i + block_size], flat_q[:, i:i + block_size],
               p[:, i:i + block_size]) for i in range(0, len(indices), block_size)]
    if workers == 1:
        computed = list(map(_calculate_block, blocks))
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            computed = list(pool.map(_calculate_block, blocks))
    supersaturated = sum(count for _, count in computed)
    if supersaturated:
        LOG.warning("Clipped dewpoint to temperature at %d supersaturated model levels",
                    supersaturated)
    values = np.full((2, mask.size), np.nan, dtype=np.float32)
    values[:, indices] = np.concatenate([result for result, _ in computed], axis=1)
    return values.reshape((2, *mask.shape))
