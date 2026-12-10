"""
How accurate were the scheduler's predictions?  Reads the router's request log (requests.jsonl).
Every prediction in it was made before its request ran, so this is a held-out evaluation.

    python tools/calibration.py                       # requests.jsonl in the current folder
    python tools/calibration.py path/to/requests.jsonl
    python tools/calibration.py --live http://127.0.0.1:9000 --key sk-fleet-...
"""
import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fleet_obs import calibration_report  # noqa: E402

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("log", nargs="?", default="requests.jsonl")
ap.add_argument("--live")
ap.add_argument("--key")
a = ap.parse_args()
if a.live:
    r = urllib.request.Request(a.live.rstrip("/") + "/admin/calibration", headers={"Authorization": f"Bearer {a.key}"})
    rep = json.loads(urllib.request.urlopen(r).read())
else:
    rep = calibration_report([json.loads(l) for l in open(a.log) if l.strip()])
o = rep["overall"]
print(f"{o['requests']} requests; p90 coverage {o['p90_coverage']} (target 0.90); "
      f"median error of the mean prediction {o['median_abs_error']}")
print(f"\n{'hardware':<9}{'model':<9}{'load':<6}{'n':>5}{'calibrated':>11}{'p90 cover':>10}{'med err':>9}"
      f"{'p90 err':>9}{'KV est/measured':>17}")
for g in rep["groups"]:
    kv = f"{g['kv_estimated_tokens']}/{g['kv_measured_tokens']}" if g["kv_requests_with_engine_data"] else "-"
    print(f"{g['hardware']:<9}{g['model']:<9}{g['load']:<6}{g['requests']:>5}{g['calibrated_share']:>11}"
          f"{str(g['p90_coverage']):>10}{g['median_abs_error']:>9}{g['p90_abs_error']:>9}{kv:>17}")
print("\n" + rep["how_to_read"])
