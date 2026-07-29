"""
Drift job (runs on a schedule, e.g. every 5 min via CronJob).

Concept: pull two windows of a metric from Prometheus (a "baseline" window,
e.g. last 24h, vs a "recent" window, e.g. last 15 min), compute a z-score of
the recent mean against the baseline distribution, and push a drift_score
metric back in via Pushgateway. Grafana alerts when |z| exceeds a threshold.

This is a simplified stand-in for what Openlayer calls "production monitoring
+ drift detection": comparing current behavior to a known-good baseline
rather than eyeballing a single dashboard.
"""
import os
import time
import statistics
import requests

PROM_URL = os.getenv("PROM_URL", "http://prometheus:9090")
PUSHGATEWAY_URL = os.getenv("PUSHGATEWAY_URL", "http://pushgateway:9091")
METRIC = "rate(agent_output_length_chars_sum[1m])"  # example: track output length drift
# NOTE: 24h/15m are the real production defaults. Shrunk here so a short local
# test session (traffic generated a few minutes ago) has enough history to
# compute a real baseline distribution instead of "insufficient data."
BASELINE_RANGE = os.getenv("DRIFT_BASELINE_RANGE", "10m")
RECENT_RANGE = os.getenv("DRIFT_RECENT_RANGE", "2m")
Z_ALERT_THRESHOLD = 2.5


def query_range_series(promql: str, start: float, end: float, step_seconds: int) -> list[float]:
    """Return a real distribution: one value per step bucket, not a single collapsed average."""
    resp = requests.get(
        f"{PROM_URL}/api/v1/query_range",
        params={"query": promql, "start": start, "end": end, "step": f"{step_seconds}s"},
        timeout=10,
    )
    resp.raise_for_status()
    result = resp.json()["data"]["result"]
    if not result:
        return []
    return [float(v[1]) for v in result[0]["values"] if v[1] not in ("NaN",)]


def compute_drift():
    now = time.time()
    baseline_seconds = _range_to_seconds(BASELINE_RANGE)
    recent_seconds = _range_to_seconds(RECENT_RANGE)

    baseline_step = max(int(baseline_seconds / 20), 15)
    baseline_vals = query_range_series(
        METRIC, start=now - baseline_seconds, end=now, step_seconds=baseline_step
    )
    recent_vals = query_range_series(
        METRIC, start=now - recent_seconds, end=now, step_seconds=max(int(recent_seconds / 5), 15)
    )

    if len(baseline_vals) < 3 or not recent_vals:
        print(
            f"insufficient data for drift calc yet "
            f"(baseline samples={len(baseline_vals)}, recent samples={len(recent_vals)}, need >=3 baseline)"
        )
        return None

    baseline_mean = statistics.mean(baseline_vals)
    baseline_stdev = statistics.pstdev(baseline_vals)
    if baseline_stdev == 0:
        print("baseline has zero variance (flat traffic) - z-score undefined, skipping")
        return None

    recent_mean = statistics.mean(recent_vals)
    z_score = (recent_mean - baseline_mean) / baseline_stdev
    return z_score


def _range_to_seconds(range_str: str) -> int:
    unit = range_str[-1]
    value = int(range_str[:-1])
    return value * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def push_drift_metric(z_score: float):
    payload = f"agent_output_drift_zscore {z_score}\n"
    resp = requests.post(f"{PUSHGATEWAY_URL}/metrics/job/drift_check", data=payload, timeout=10)
    resp.raise_for_status()


if __name__ == "__main__":
    z = compute_drift()
    if z is not None:
        print(f"drift z-score: {z:.3f} (alert if |z| > {Z_ALERT_THRESHOLD})")
        push_drift_metric(z)
    else:
        print("skipping push, no data")
