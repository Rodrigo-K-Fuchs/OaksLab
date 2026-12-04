"""Private behavioral recordings, calibration and distribution comparisons.

python -m core.behavior calibrate manual.jsonl timing.json
python -m core.behavior compare manual.jsonl bot.jsonl [--metadata]
python -m core.behavior scores predictions.jsonl
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from core.timing import ActionKind, PointerSample, TimingConfig

METRICS = ("reaction_ms", "interval_ms", "hold_ms", "movement_ms", "distance_px", "x", "y")


class BehaviorRecorder:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        self.path = folder / f"{stamp}.behavior.jsonl"
        self._file = self.path.open("x", encoding="utf-8")
        self.metadata_path = self.path.with_suffix(".metadata.jsonl")
        self._metadata = self.metadata_path.open("x", encoding="utf-8")

    def record(self, kind: str, data: dict, mode: str) -> None:
        if not isinstance(data, dict) or self._file.closed:
            return
        row = {"ts": time.time(), "mode": mode}
        if kind == "metadata":
            for key in ("webdriver", "trusted_input"):
                if type(data.get(key)) is bool:
                    row[key] = data[key]
            if data.get("visibility") in ("visible", "hidden"):
                row["visibility"] = data["visibility"]
            for key in ("width", "height"):
                if type(data.get(key)) is int and 0 <= data[key] <= 100000:
                    row[key] = data[key]
            output = self._metadata
        else:
            if data.get("event") not in ("sample", "protocol_action", "key", "visibility", "ready", "dispatch", "outcome", "stopped"):
                return
            row["event"] = data["event"]
            if data.get("action_type") in set(ActionKind):
                row["action_type"] = data["action_type"]
            if type(data.get("visible")) is bool:
                row["visible"] = data["visible"]
            for key in (*METRICS, "delay_ms"):
                value = data.get(key)
                if type(value) in (float, int) and math.isfinite(value) and 0 <= value <= 86400000:
                    row[key] = value
            if data.get("outcome") in ("success", "failure", "unknown", "replan"):
                row["outcome"] = data["outcome"]
            output = self._file
        output.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        output.flush()

    def close(self):
        self._file.close()
        self._metadata.close()


def read_rows(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as stream:
        for n, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"{path.name}:{n}: invalid JSON") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{path.name}:{n}: expected an object")
            rows.append(row)
    return rows


def samples(rows, *, manual_only=False):
    return [r for r in rows if r.get("action_type") in set(ActionKind) and (
        r.get("event") == "sample" and r.get("visible") is True and (not manual_only or r.get("mode") == "manual")
        or not manual_only and r.get("event") == "protocol_action" and r.get("mode") in ("protocol", "timed_protocol"))]


def values(rows, key):
    return [r[key] for r in rows if type(r.get(key)) in (int, float) and math.isfinite(r[key]) and r[key] >= 0]


def calibrate(rows) -> tuple[TimingConfig, list[str]]:
    rows = samples(rows, manual_only=True)
    if not rows:
        raise ValueError("no visible manual samples; pause bot actions while recording")
    config, missing = TimingConfig(), []
    for kind in ActionKind:
        measured = [x for x in values([r for r in rows if r["action_type"] == kind], "reaction_ms") if x <= 30000]
        if measured:
            config.samples[kind] = measured[-10000:]
        else:
            missing.append(kind.value)
    for row in rows:
        if not all(k in row for k in ("distance_px", "movement_ms", "hold_ms", "x", "y")):
            continue
        try:
            config.pointer_samples.append(PointerSample(**{k: row[k] for k in
                ("distance_px", "movement_ms", "hold_ms", "x", "y")}))
        except ValueError:
            continue
    config.pointer_samples = config.pointer_samples[-10000:]
    return config, missing


def ks_distance(a: list[float], b: list[float]) -> float | None:
    if not a or not b:
        return None
    a, b = sorted(a), sorted(b)
    i = j = 0
    distance = 0.0
    for value in sorted(set(a + b)):
        while i < len(a) and a[i] <= value:
            i += 1
        while j < len(b) and b[j] <= value:
            j += 1
        distance = max(distance, abs(i / len(a) - j / len(b)))
    return distance


def compare(manual, bot):
    left, right = samples(manual, manual_only=True), samples(bot)
    right = [r for r in right if r.get("mode") != "manual"]
    report = {}
    for kind in ActionKind:
        a = [r for r in left if r["action_type"] == kind]
        b = [r for r in right if r["action_type"] == kind]
        report[kind.value] = {}
        for metric in METRICS:
            x, y = values(a, metric), values(b, metric)
            report[kind.value][metric] = {"manual_n": len(x), "bot_n": len(y),
                "manual_median": statistics.median(x) if x else None,
                "bot_median": statistics.median(y) if y else None, "ks": ks_distance(x, y)}
    return report


def scores(rows):
    """Score a supplied detector, separately for behavior and behavior+metadata runs."""
    grouped = defaultdict(list)
    for row in rows:
        if (row.get("features") not in ("behavior", "behavior+metadata") or
                row.get("label") not in ("manual", "bot") or type(row.get("flagged")) is not bool):
            raise ValueError("predictions require features, label (manual/bot), flagged (boolean)")
        grouped[row["features"]].append(row)
    report = {}
    for name, group in grouped.items():
        manual = [r for r in group if r["label"] == "manual"]
        bots = [r for r in group if r["label"] == "bot"]
        report[name] = {"manual_n": len(manual), "bot_n": len(bots),
            "false_positive_rate": sum(r["flagged"] for r in manual) / len(manual) if manual else None,
            "bot_detection_rate": sum(r["flagged"] for r in bots) / len(bots) if bots else None}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    cal = sub.add_parser("calibrate")
    cal.add_argument("recording", type=Path)
    cal.add_argument("output", type=Path)
    comp = sub.add_parser("compare")
    comp.add_argument("manual", type=Path)
    comp.add_argument("bot", type=Path)
    comp.add_argument("--metadata", action="store_true")
    score = sub.add_parser("scores")
    score.add_argument("predictions", type=Path)
    args = parser.parse_args()
    if args.command == "calibrate":
        config, missing = calibrate(read_rows(args.recording))
        args.output.write_text(config.model_dump_json(indent=2), encoding="utf-8")
        print(json.dumps({"output": str(args.output), "uncalibrated_action_types": missing}))
    elif args.command == "scores":
        print(json.dumps(scores(read_rows(args.predictions)), indent=2))
    else:
        report = {"behavior": compare(read_rows(args.manual), read_rows(args.bot))}
        if args.metadata:
            report["browser_metadata"] = {
                name: read_rows(path.with_suffix(".metadata.jsonl"))
                for name, path in (("manual", args.manual), ("bot", args.bot))}
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
