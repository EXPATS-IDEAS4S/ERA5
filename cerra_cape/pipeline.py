#!/usr/bin/env python3
"""Download CERRA analyses, calculate Alpine mixed-layer CAPE/CIN, and upload."""

import argparse
import hashlib
import json
import logging
import shutil
import tempfile
import zipfile
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path

import boto3
import cdsapi
import metpy
import numpy as np
import xarray as xr
from botocore.exceptions import ClientError

from science import calculate, prepare_profiles

LOG = logging.getLogger("cerra_cape")
HOURS = tuple(range(0, 24, 3))
METHOD = "metpy-50hpa-lowest-model-level-v1"
PLACEHOLDER = "s3://replace-with-your-bucket/cerra-cape"


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2025, 4, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2025, 9, 30))
    parser.add_argument("--area", type=float, nargs=4, metavar=("N", "W", "S", "E"),
                        default=(52, 5, 42, 16))
    parser.add_argument("--work-dir", type=Path,
                        default=Path("/expats-sfs/other_data/reanalysis/CERRA/model_levels/2025"))
    parser.add_argument("--s3", default=PLACEHOLDER, help="Existing s3://bucket/prefix")
    parser.add_argument("--endpoint-url", help="Optional S3-compatible endpoint URL")
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    n, w, s, e = args.area
    if args.start > args.end or not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
        parser.error("Invalid date interval or area")
    if args.workers < 1:
        parser.error("--workers must be at least one")
    if not args.s3.startswith("s3://") or args.s3 == PLACEHOLDER:
        parser.error("Set --s3 to an existing bucket and optional prefix")
    bucket, _, prefix = args.s3[5:].partition("/")
    if not bucket or any(c in bucket for c in "?#"):
        parser.error("Invalid S3 bucket")
    args.bucket, args.prefix = bucket, prefix.strip("/")
    return args


def request_for(instant, model):
    request = {
        "data_type": ["reanalysis"],
        "year": [f"{instant.year:04d}"],
        "month": [f"{instant.month:02d}"],
        "day": [f"{instant.day:02d}"],
        "time": [f"{instant.hour:02d}:00"],
        "data_format": "netcdf",
    }
    if model:
        request.update(variable=["specific_humidity", "temperature"],
                       model_level=[str(i) for i in range(1, 107)])
    else:
        request.update(variable=["surface_pressure"], level_type="surface_or_atmosphere",
                       product_type="analysis")
    return request


def retrieve(client, dataset, request, path):
    if path.is_file() and path.stat().st_size:
        LOG.info("Reusing %s; it will be validated before processing", path)
        return
    partial = path.with_suffix(".partial")
    LOG.info("Requesting %s for %s %s", dataset, request["day"][0], request["time"][0])
    client.retrieve(dataset, request).download(str(partial))
    if not partial.is_file() or partial.stat().st_size == 0:
        raise RuntimeError(f"CDS returned an empty download: {partial}")
    partial.replace(path)


@contextmanager
def open_download(path, scratch):
    """Open NetCDF or a CDS ZIP of NetCDF files without trusting ZIP paths."""
    with ExitStack() as stack:
        paths = [path]
        if zipfile.is_zipfile(path):
            folder = stack.enter_context(tempfile.TemporaryDirectory(dir=scratch, prefix="unpack-"))
            paths = []
            with zipfile.ZipFile(path) as archive:
                for index, info in enumerate(archive.infolist()):
                    if info.is_dir():
                        continue
                    if not info.filename.lower().endswith((".nc", ".nc4")):
                        raise ValueError(f"Unexpected member in CDS ZIP: {info.filename}")
                    extracted = Path(folder) / f"{index}.nc"
                    with archive.open(info) as source, extracted.open("wb") as target:
                        shutil.copyfileobj(source, target)
                    paths.append(extracted)
            if not paths:
                raise ValueError(f"Empty CDS ZIP: {path}")
        datasets = [stack.enter_context(xr.open_dataset(p, engine="netcdf4")) for p in paths]
        yield xr.merge(datasets, join="exact", compat="no_conflicts")


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def remote_metadata(s3, bucket, key):
    try:
        return s3.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def verify_remote(s3, bucket, key, expected_hash, expected_size):
    response = s3.get_object(Bucket=bucket, Key=key)
    checksum = hashlib.sha256()
    size = 0
    body = response["Body"]
    try:
        for block in iter(lambda: body.read(8 * 1024 * 1024), b""):
            checksum.update(block)
            size += len(block)
    finally:
        body.close()
    if size != expected_size or checksum.hexdigest() != expected_hash:
        raise RuntimeError(f"S3 verification failed for s3://{bucket}/{key}")


def upload_verified(s3, bucket, key, path, signature):
    sha = digest(path)
    metadata = remote_metadata(s3, bucket, key)
    if metadata is None:
        s3.upload_file(str(path), bucket, key,
                       ExtraArgs={"Metadata": {"sha256": sha, "pipeline": signature}})
    elif (metadata.get("Metadata", {}).get("sha256") != sha
          or metadata.get("Metadata", {}).get("pipeline") != signature):
        raise RuntimeError(f"Refusing to overwrite a different existing S3 object: {key}")
    verify_remote(s3, bucket, key, sha, path.stat().st_size)


def already_uploaded(s3, bucket, key, signature):
    metadata = remote_metadata(s3, bucket, key)
    if metadata is None:
        return False
    tags = metadata.get("Metadata", {})
    if tags.get("pipeline") != signature or not tags.get("sha256"):
        raise RuntimeError(f"Existing S3 object has different or missing pipeline metadata: {key}")
    verify_remote(s3, bucket, key, tags["sha256"], metadata["ContentLength"])
    return True


def cleanup_day(raw_dir, day, filename):
    if not raw_dir.is_dir():
        return
    for hour in HOURS:
        stem = f"{day:%Y%m%d}_{hour:02d}"
        for kind in ("model", "surface"):
            (raw_dir / f"{stem}_{kind}.nc").unlink(missing_ok=True)
            (raw_dir / f"{stem}_{kind}.partial").unlink(missing_ok=True)
    (raw_dir / filename).unlink(missing_ok=True)
    (raw_dir / (filename + ".partial")).unlink(missing_ok=True)


def daily_product(day, raw_dir, client, area, workers):
    fields = []
    lat_out = lon_out = None
    for hour in HOURS:
        instant = datetime.combine(day, time(hour))
        stem = f"{day:%Y%m%d}_{hour:02d}"
        model = raw_dir / f"{stem}_model.nc"
        surface = raw_dir / f"{stem}_surface.nc"
        retrieve(client, "reanalysis-cerra-model-levels", request_for(instant, True), model)
        retrieve(client, "reanalysis-cerra-single-levels", request_for(instant, False), surface)
        with open_download(model, raw_dir) as model_ds, open_download(surface, raw_dir) as surface_ds:
            t, q, sp, lat, lon, mask = prepare_profiles(model_ds, surface_ds, instant, area)
            LOG.info("Calculating %s: %d grid points", instant, np.count_nonzero(mask))
            result = calculate(t, q, sp, mask, workers=workers)
        if lat_out is not None and (not lat.equals(lat_out) or not lon.equals(lon_out)):
            raise ValueError("Grids changed between times")
        lat_out, lon_out = lat, lon
        fields.append(result)
    values = np.stack(fields)
    dims = ("time", *lat_out.dims)
    ds = xr.Dataset(
        {"CAPE_ML": (dims, values[:, 0]), "CIN_ML": (dims, values[:, 1])},
        coords={"time": np.array([np.datetime64(datetime.combine(day, time(hour)), "s")
                                  for hour in HOURS]),
                "latitude": lat_out, "longitude": lon_out},
        attrs={"title": "CERRA mixed-layer CAPE and CIN over the Alps",
               "method": METHOD,
               "description": "MetPy 50 hPa mixed parcel starting at the lowest CERRA "
                              "model level; pseudo-adiabatic, not an exact ICON diagnostic. "
                              "Supersaturated dewpoints are clipped to temperature.",
               "area_north_west_south_east": json.dumps(list(area)),
               "source": "CERRA reanalysis model-level temperature and specific humidity, "
                         "and single-level surface pressure"},
    )
    for name in ("CAPE_ML", "CIN_ML"):
        ds[name].attrs = {"units": "J kg-1",
                          "long_name": f"{name.split('_')[0]} for a 50 hPa mixed-layer parcel"}
    return ds


def run(args):
    s3 = boto3.client("s3", endpoint_url=args.endpoint_url)
    signature = hashlib.sha256(json.dumps(
        {"method": METHOD, "metpy_version": metpy.__version__,
         "area": list(args.area), "hours": HOURS},
        sort_keys=True).encode()).hexdigest()
    root = args.work_dir / "cerra_cape_pipeline"
    if root.is_symlink():
        raise ValueError(f"Pipeline work directory must not be a symlink: {root}")
    root.mkdir(parents=True, exist_ok=True)
    client = None
    day = args.start
    while day <= args.end:
        filename = f"CERRA_MLCAPE_MLCIN_{day:%Y%m%d}.nc"
        key = "/".join(filter(None, (args.prefix, filename)))
        raw_dir = root / f"{day:%Y%m%d}"
        if raw_dir.is_symlink():
            raise ValueError(f"Day directory must not be a symlink: {raw_dir}")
        if already_uploaded(s3, args.bucket, key, signature):
            LOG.info("Verified existing S3 object %s; skipping", key)
            cleanup_day(raw_dir, day, filename)
            day += timedelta(days=1)
            continue
        raw_dir.mkdir(exist_ok=True)
        if client is None:
            client = cdsapi.Client()
        output = raw_dir / filename
        partial_output = raw_dir / (filename + ".partial")
        ds = daily_product(day, raw_dir, client, args.area, args.workers)
        ds.to_netcdf(partial_output, encoding={
            name: {"zlib": True, "complevel": 4} for name in ("CAPE_ML", "CIN_ML")
        })
        partial_output.replace(output)
        upload_verified(s3, args.bucket, key, output, signature)
        LOG.info("Verified upload to s3://%s/%s; deleting pipeline raw files", args.bucket, key)
        cleanup_day(raw_dir, day, filename)
        day += timedelta(days=1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(parse_args())
