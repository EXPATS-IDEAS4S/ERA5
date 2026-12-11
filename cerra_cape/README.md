# CERRA mixed-layer CAPE and CIN

This pipeline downloads full-domain CERRA **analysis** temperature and specific
humidity on all 106 model levels, plus analysis surface pressure, at each
3-hourly time. It crops the native CERRA grid locally to 52–42°N, 5–16°E,
calculates CAPE and CIN, writes one NetCDF per day, verifies its S3 upload by
reading it back and comparing SHA-256, and only then removes this pipeline's
raw files and local daily product. It never deletes files belonging to the
existing `cerra_download.py` script.

The calculation is **not the exact ICON diagnostic**: it uses MetPy's
`mixed_layer_cape_cin` with a 50 hPa mixed parcel starting at the lowest CERRA
model level (roughly 10 m above ground), and pseudo-adiabatic parcel ascent.
Pressure on each full level is the mean of its bounding hybrid half-level
pressures, `p_half = A + B * surface_pressure`. The coefficients in
`cerra_half_levels.csv` are extracted from the [CERRA vertical level table](https://confluence.ecmwf.int/download/attachments/272323672/CERRA_vertical_level_information_update-2.xlsx),
linked from the [CERRA user guide](https://confluence.ecmwf.int/spaces/CKB/pages/272323672/Copernicus+European+Regional+ReAnalysis+CERRA+product+user+guide).
Specific humidity is converted to dewpoint; zero humidity is floored at
1e-12 kg/kg and supersaturated dewpoints are clipped to temperature (logged).
MetPy CIN is **negative or zero**. Confirm ICON's parcel definition, CIN sign,
and integration conventions before comparing magnitudes. Regrid or collocate
the native CERRA output with ICON's unstructured grid; this pipeline does not
perform that comparison.

The output variables `CAPE_ML` and `CIN_ML` have dimensions `(time, y, x)`
(the actual spatial dimension names depend on the input), units `J kg-1`,
and 2-D latitude/longitude coordinates. Cells outside the requested bounding
box are NaN. This is not ICON's `(time, lev, ncells)` grid.

## Setup

Use Python 3.9 or newer and install the dependencies in a dedicated environment:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Configure CDS credentials and accept both the CERRA model-level and
single-level dataset licences in your CDS account. Configure AWS credentials
using your normal AWS profile or environment. Create the bucket separately;
the pipeline does not create buckets. Its default S3 name is a placeholder and
the program refuses to run until `--s3` is provided.

First run a **single day** and inspect the resulting product:

```bash
python pipeline.py --start 2025-04-01 --end 2025-04-01 \
  --s3 s3://YOUR-BUCKET/cerra-cape --workers 4
```

For the full interval (defaults: 1 April through 30 September 2025 inclusive,
00/03/06/09/12/15/18/21 UTC), omit the date arguments. Use `--area N W S E`,
`--work-dir PATH`, and optionally `--endpoint-url URL` for an S3-compatible
service. Run only one pipeline instance for a given work directory and S3
prefix. Use `python pipeline.py --help` for all options.

The default work directory is
`/expats-sfs/other_data/reanalysis/CERRA/model_levels/2025/cerra_cape_pipeline/`.
Allow substantial free space: all eight full-domain raw profiles are retained
until the daily upload is verified, and conversion/unpacking can use extra
space. At 106 levels, 1069×1069 grid points, two 32-bit variables and eight
times, model data alone are roughly 7.2 GiB/day uncompressed; actual CDS file
sizes may differ. CDS requests can queue for a long time. Calculating hundreds
of thousands of profiles per day can also be CPU-intensive; choose `--workers`
to suit the machine.

On any error, execution stops and raw files remain for inspection/retry.
Restarting reuses existing downloads, validates their times, grids, units and
levels, and recomputes the day. A previously uploaded object is skipped only
after its method/area/version metadata and full checksum are verified; leftover
pipeline files for that day are then cleaned up. A conflicting existing object
is never deliberately overwritten. Changing area or MetPy version requires a
different S3 prefix or removal of the old objects by the bucket owner.

Run local tests with `python -m pytest -q`. These do not contact CDS or S3.
