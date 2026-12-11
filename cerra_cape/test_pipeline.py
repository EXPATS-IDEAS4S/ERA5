import io
import zipfile
from datetime import date, datetime
from types import SimpleNamespace

import numpy as np
import pytest
import xarray as xr
from metpy.calc import dewpoint_from_specific_humidity, mixed_layer_cape_cin
from metpy.units import units

import pipeline
import science


def example_datasets():
    a, b = science.coefficients()
    p = a + b * 100000
    temp = 288 * (p / 100000) ** 0.15
    humidity = 0.008 * (p / 100000) ** 2
    shape = (106, 2, 2)
    coords = {"hybrid": np.arange(1, 107), "y": [0, 1], "x": [0, 1],
              "time": np.datetime64("2025-04-01T00:00"),
              "latitude": (("y", "x"), [[46.0, 46.0], [53.0, 53.0]]),
              "longitude": (("y", "x"), [[8.0, 18.0], [8.0, 18.0]])}
    model = xr.Dataset(
        {"t": (("hybrid", "y", "x"), np.broadcast_to(temp[:, None, None], shape),
               {"units": "K"}),
         "q": (("hybrid", "y", "x"), np.broadcast_to(humidity[:, None, None], shape),
               {"units": "kg kg**-1"})}, coords=coords)
    surface = xr.Dataset(
        {"sp": (("y", "x"), np.full((2, 2), 100000.), {"units": "Pa"})},
        coords={key: value for key, value in coords.items() if key != "hybrid"})
    return model, surface


def test_hybrid_pressures_and_profile_match_metpy():
    a, b = science.coefficients()
    assert len(a) == 106
    assert a[0] + 101325 * b[0] == pytest.approx(100)
    assert a[-1] + 101325 * b[-1] == pytest.approx(101199.999907, abs=0.001)
    p = (a + b * 100000)[::-1]
    t = 288 * (p / 100000) ** 0.15
    q = 0.008 * (p / 100000) ** 2
    actual = science.calculate(t[:, None, None], q[:, None, None],
                               np.array([[100000.]]), np.array([[True]]))
    td = dewpoint_from_specific_humidity(p * units.Pa, q * units.dimensionless)
    expected = mixed_layer_cape_cin(p * units.Pa, t * units.K, td, depth=50 * units.hPa)
    assert actual[:, 0, 0] == pytest.approx([v.to("J/kg").magnitude for v in expected])


def test_unstable_synthetic_sounding():
    a, b = science.coefficients()
    p = (a + b * 100000)[::-1]
    t = np.maximum(210, 300 * (p / 100000) ** 0.20)
    q = 0.012 * (p / 100000) ** 3
    result = science.calculate(t[:, None, None], q[:, None, None],
                               np.array([[100000.]]), np.array([[True]]))
    assert result[:, 0, 0] == pytest.approx([441.8021, -136.0395], abs=0.2)


def test_mask_and_parallel_processing():
    a, b = science.coefficients()
    p = (a + b * 100000)[::-1]
    t = np.broadcast_to(np.maximum(210, 300 * (p / 100000) ** 0.20)[:, None, None],
                        (106, 2, 2))
    q = np.broadcast_to((0.012 * (p / 100000) ** 3)[:, None, None], t.shape)
    mask = np.array([[True, False], [False, True]])
    result = science.calculate(t, q, np.full((2, 2), 100000.), mask, workers=2, block_size=1)
    assert np.isfinite(result[:, mask]).all()
    assert np.isnan(result[:, ~mask]).all()


def test_prepare_validates_and_crops():
    model, surface = example_datasets()
    t, q, sp, lat, lon, mask = science.prepare_profiles(
        model, surface, datetime(2025, 4, 1), (52, 5, 42, 16))
    assert t.shape == q.shape == (106, 1, 1)
    assert sp.shape == mask.shape == (1, 1)
    assert bool(mask[0, 0])
    assert lat.values[0, 0] == 46 and lon.values[0, 0] == 8
    assert np.isfinite(science.calculate(t, q, sp, mask)).all()
    with pytest.raises(ValueError, match="Unexpected time"):
        science.prepare_profiles(model, surface, datetime(2025, 4, 2), (52, 5, 42, 16))
    with pytest.raises(ValueError, match="106"):
        science.prepare_profiles(model.isel(hybrid=slice(1, None)), surface,
                                 datetime(2025, 4, 1), (52, 5, 42, 16))


def test_requests_include_surface_analysis():
    request = pipeline.request_for(datetime(2025, 4, 1), False)
    assert request["variable"] == ["surface_pressure"]
    assert request["level_type"] == "surface_or_atmosphere"
    assert request["product_type"] == "analysis"
    assert "area" not in request


class FakeS3:
    def __init__(self, corrupt=False):
        self.payload = None
        self.meta = None
        self.corrupt = corrupt

    def head_object(self, **kwargs):
        if self.payload is None:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"Metadata": self.meta, "ContentLength": len(self.payload)}

    def upload_file(self, filename, bucket, key, ExtraArgs):
        self.payload = open(filename, "rb").read()
        self.meta = ExtraArgs["Metadata"]

    def get_object(self, **kwargs):
        payload = self.payload + b"bad" if self.corrupt else self.payload
        return {"Body": io.BytesIO(payload)}


def test_s3_checksum_and_no_overwrite(tmp_path):
    output = tmp_path / "output.nc"
    output.write_bytes(b"daily product")
    s3 = FakeS3()
    pipeline.upload_verified(s3, "bucket", "key", output, "signature")
    assert pipeline.already_uploaded(s3, "bucket", "key", "signature")
    output.write_bytes(b"different product")
    with pytest.raises(RuntimeError, match="Refusing to overwrite"):
        pipeline.upload_verified(s3, "bucket", "key", output, "signature")
    s3.corrupt = True
    with pytest.raises(RuntimeError, match="verification failed"):
        pipeline.already_uploaded(s3, "bucket", "key", "signature")


def test_failed_upload_preserves_raw(tmp_path, monkeypatch):
    day = date(2025, 4, 1)
    raw_dir = tmp_path / "cerra_cape_pipeline" / "20250401"
    raw_dir.mkdir(parents=True)
    raw = raw_dir / "20250401_00_model.nc"
    raw.write_bytes(b"raw data")
    s3 = FakeS3(corrupt=True)
    monkeypatch.setattr(pipeline.boto3, "client", lambda *a, **k: s3)
    monkeypatch.setattr(pipeline.cdsapi, "Client", lambda: object())
    monkeypatch.setattr(pipeline, "daily_product",
                        lambda *a: xr.Dataset({"CAPE_ML": ("x", [1.]),
                                               "CIN_ML": ("x", [-1.])}))
    args = SimpleNamespace(endpoint_url=None, area=(52, 5, 42, 16), work_dir=tmp_path,
                           start=day, end=day, bucket="bucket", prefix="", workers=1)
    with pytest.raises(RuntimeError, match="verification failed"):
        pipeline.run(args)
    assert raw.read_bytes() == b"raw data"


def test_daily_workflow_writes_verifies_and_cleans(tmp_path, monkeypatch):
    class FakeCDS:
        def retrieve(self, dataset, request):
            model, surface = example_datasets()
            instant = np.datetime64(f"2025-04-01T{request['time'][0]}")
            data = (model if dataset.endswith("model-levels") else surface).assign_coords(time=instant)

            class Download:
                def download(self, filename):
                    data.to_netcdf(filename)

            return Download()

    s3 = FakeS3()
    monkeypatch.setattr(pipeline.boto3, "client", lambda *a, **k: s3)
    monkeypatch.setattr(pipeline.cdsapi, "Client", FakeCDS)
    args = SimpleNamespace(endpoint_url=None, area=(52, 5, 42, 16), work_dir=tmp_path,
                           start=date(2025, 4, 1), end=date(2025, 4, 1),
                           bucket="bucket", prefix="results", workers=1)
    pipeline.run(args)
    day_dir = tmp_path / "cerra_cape_pipeline" / "20250401"
    assert not list(day_dir.iterdir())
    output = tmp_path / "result.nc"
    output.write_bytes(s3.payload)
    with xr.open_dataset(output) as ds:
        assert ds.CAPE_ML.shape == (8, 1, 1)
        assert ds.CIN_ML.shape == (8, 1, 1)
        assert ds.CAPE_ML.attrs["units"] == "J kg-1"
        assert np.isfinite(ds.CAPE_ML).all()
    pipeline.run(args)


def test_zip_download_format(tmp_path):
    model, _ = example_datasets()
    file = tmp_path / "source.nc"
    model.to_netcdf(file)
    archive = tmp_path / "archive.nc"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(file, "nested/model.nc")
    with pipeline.open_download(archive, tmp_path) as ds:
        assert set(ds.data_vars) == {"t", "q"}
