"""Run on the Pi (Linux, Python 3.8+) to measure the complete standalone v4 runtime."""
import csv
import json
import platform
import resource
import statistics
import time
from pathlib import Path

root = Path(__file__).resolve().parent
from forecast import forecast, load_model  # noqa: E402

with (root / 'example_input.csv').open() as f:
    rows = list(csv.DictReader(f))
start = time.perf_counter()
model = load_model()
load_ms = 1000 * (time.perf_counter() - start)
durations = []
for iteration in range(21):
    start = time.perf_counter()
    result = forecast(rows, model)
    if iteration:
        durations.append(1000 * (time.perf_counter() - start))
print(json.dumps(dict(machine=platform.machine(), python=platform.python_version(),
                      load_ms=round(load_ms, 1), median_forecast_ms=round(statistics.median(durations), 1),
                      process_peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                      model_bytes=(root / 'weights.bin.gz').stat().st_size), indent=2))
