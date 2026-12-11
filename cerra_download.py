
import cdsapi
from pathlib import Path
import time

# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

dataset = "reanalysis-cerra-model-levels"

base_dir = Path(
    "/expats-sfs/other_data/reanalysis/CERRA/model_levels/2025"
)

years = ["2025"]

months = ["07"]

days = [1]

times = [
    "00:00", "03:00", "06:00", "09:00",
    "12:00", "15:00", "18:00", "21:00"
]

client = cdsapi.Client()

# --------------------------------------------------
# BASE REQUEST
# --------------------------------------------------

base_request = {
    "variable": [
        "specific_humidity",
        "temperature"
    ],

    "model_level": [
        str(i) for i in range(1, 107)
    ],

    "data_type": ["reanalysis"],

    "year": years,

    "data_format": "netcdf"
}

# --------------------------------------------------
# DOWNLOAD LOOP
# --------------------------------------------------

for month in months:

    
    print(f"\n========== {month} ==========")

    for day in days:

        day_str = f"{day:02d}"

        # Create monthly and daily folders
        output_dir = (
            base_dir
            / f"{month}"
            / day_str
        )

        output_dir.mkdir(
            parents=True,
            exist_ok=True
        )

        for hour in times:

            time_str = hour.replace(":", "")

            output_file = (
                output_dir
                / f"CERRA_2025{month}{day_str}_{time_str}.nc"
            )

            # Skip already downloaded files
            if output_file.exists() and output_file.stat().st_size > 0:
                print(f"Already exists: {output_file.name}")
                continue

            print(
                f"Downloading {month}/{day_str} at {hour} UTC"
            )

            request = base_request.copy()

            request["month"] = [month]
            request["day"] = [f"{day:02d}"]
            request["time"] = [hour]

            try:

                client.retrieve(
                    dataset,
                    request
                ).download(str(output_file))

                print(f"Completed: {output_file.name}")

                # Small pause between requests
                time.sleep(2)

            except Exception as e:

                print(
                    f"FAILED: {month}/{day_str} "
                    f"{hour} UTC: {e}"
                )

                # Remove incomplete output, if present
                if output_file.exists():
                    output_file.unlink()

                time.sleep(10)

print("\nAll download requests processed.")

#nohup 400763