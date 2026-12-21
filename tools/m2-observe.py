#!/usr/bin/env python3
"""Read-only mTLS sampling for an already paired lab. Never wakes the phone."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import runpy
import sys
import time

def main():
    parser = argparse.ArgumentParser(description="OnePlus 13 clone reachability without ADB")
    parser.add_argument("--minutes", type=int, default=45)
    args = parser.parse_args()
    if not 1 <= args.minutes <= 1440:
        parser.error("minutes must be 1..1440")
    mod = runpy.run_path(str(Path(__file__).with_name("m2-check.py")))
    phone = mod["Phone"]()
    status = phone.status()
    binding = status.get("binding")
    if not binding or status.get("adapter_id") != "wechat-3240-pjz110-u999":
        return 2
    start = time.monotonic()
    when = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    dest = mod["ROOT"] / "out" / ("m2-health-" + when + ".jsonl")
    count = args.minutes * 4 + 1
    ready = registered = 0
    os.umask(0o077)
    with dest.open("x", buffering=1) as out:
        for index in range(count):
            time.sleep(max(0, start + 15 * index - time.monotonic()))
            stamp = dt.datetime.now(dt.timezone.utc)
            row = {"sample": index, "at": stamp.isoformat(timespec="seconds")}
            try:
                s = phone.request("GET", "status")
                if s.get("binding") != binding:
                    row["error"] = "binding_changed"
                    print(json.dumps(row), file=out)
                    break
                ok = s.get("service") == s.get("hook") == "ready"
                ready += int(ok)
                ack = ok and s.get("power_lease") == "registered"
                registered += int(ack)
                row.update(ready=ok, lease_confirmed=ack)
                if s.get("last_probe_at"):
                    last = dt.datetime.fromisoformat(s["last_probe_at"].replace("Z", "+00:00"))
                    row["age_ms"] = round((stamp-last).total_seconds()*1000)
            except Exception as exc:
                row["error"] = type(exc).__name__
            print(json.dumps(row), file=out)
    print(f"samples={index+1}/{count} ready={ready} lease_confirmed={registered} output={dest.name}")
    return 0 if ready == count and registered == count else 2

if __name__ == "__main__":
    sys.exit(main())
