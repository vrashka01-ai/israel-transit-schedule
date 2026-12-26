#!/usr/bin/env python3
"""Offline safety gate for the stop-only schedule Pages artifact.

A successful run checks every compressed reference, current service-day
coverage, nonempty schedules, and previous publication statistics. It writes
build-stats.json atomically only after all checks pass. No network is used.
"""

import argparse
import gzip
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo


CAP = 100000
TIMEZONE = "Asia/Jerusalem"
HEADER = ("generatedAt", "validFrom", "validThrough", "timezone", "gridDivisor")
COUNTS = ("stops", "scheduleParts", "stopTimes")
STOP_FIELDS = ("id", "code", "name", "lat", "lon")


class InvalidPublication(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise InvalidPublication(message)


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def canonical_day(value):
    require(isinstance(value, str), "service date must be text")
    result = date.fromisoformat(value)
    require(result.isoformat() == value, "service date must use YYYY-MM-DD")
    return result


def stop_fields(obj):
    out = {key: obj[key] for key in STOP_FIELDS}
    require(all(isinstance(out[k], str) for k in ("id", "code", "name")) and bool(out["id"]),
            "invalid stop identity")
    require(type(out["lat"]) in (float, int) and -90 <= out["lat"] <= 90
            and type(out["lon"]) in (float, int) and -180 <= out["lon"] <= 180,
            "invalid stop coordinate")
    return out


def unique_records(rows, kind):
    require(isinstance(rows, list), f"{kind} must be an array")
    records = {}
    for row in rows:
        key = row["id"]
        require(isinstance(key, str) and bool(key) and key not in records,
                f"missing or duplicate {kind} identifier")
        records[key] = row
    return records


class Artifact:
    def __init__(self, output):
        self.root = output.resolve(strict=True)
        require(self.root.is_dir() and not output.is_symlink(), "invalid artifact directory")
        self.seen = {}

    def path(self, relative, parent=None):
        require(isinstance(relative, str) and bool(relative) and "\\" not in relative,
                "invalid artifact reference")
        posix = PurePosixPath(relative)
        require(not posix.is_absolute() and all(part not in ("", ".", "..") for part in relative.split("/")),
                "unsafe artifact reference")
        require(relative.endswith(".json.gz"), "artifact references must name gzip JSON files")
        candidate = self.root / posix
        if not candidate.is_file() and parent is not None:
            candidate = parent / posix
        require(candidate.is_relative_to(self.root), "artifact path escapes output")
        require(not any(part.is_symlink() for part in (candidate, *candidate.parents)
                        if part.is_relative_to(self.root)), "symlink in artifact reference")
        require(candidate.is_file() and candidate.resolve().is_relative_to(self.root),
                "missing or unsafe referenced payload")
        return candidate

    def read(self, relative, descriptor=None, parent=None):
        path = self.path(relative, parent)
        size = path.stat().st_size
        require(0 < size <= CAP, "compressed payload outside byte cap")
        compressed = path.read_bytes()
        sha = hashlib.sha256(compressed).hexdigest()
        require(len(compressed) == size, "payload changed while reading")
        if descriptor is not None:
            require(integer(descriptor["sizeBytes"], 1) and descriptor["sizeBytes"] == size
                    and isinstance(descriptor["sha256"], str)
                    and descriptor["sha256"] == sha, "payload size or SHA-256 mismatch")
        key = path.relative_to(self.root).as_posix()
        require(key not in self.seen, "payload referenced more than once unexpectedly")
        self.seen[key] = (size, sha)
        return path, json.loads(gzip.decompress(compressed))

    def referenced(self, descriptor, parent=None):
        return self.read(descriptor["file"], descriptor, parent)

    def complete(self):
        files = set()
        for item in self.root.rglob("*"):
            require(not item.is_symlink(), "symlink in publication directory")
            if item.is_file():
                key = item.relative_to(self.root).as_posix()
                if key == "build-stats.json":
                    continue
                require(key.endswith(".json.gz"), "unexpected non-payload file in publication")
                files.add(key)
        require(files == set(self.seen), "missing or orphan unreferenced payload")


def catalog_key(kind, stop, grid):
    if kind == "geo":
        return f"{math.floor(stop['lat'] * grid)}_{math.floor(stop['lon'] * grid)}"
    code = stop["code"]
    require(bool(code), "uncoded stop in code catalog")
    return code[:3] if re.fullmatch(r"[0-9]+", code) else "non-numeric"


def catalogs(artifact, root):
    descriptors = root["catalogs"]
    require(isinstance(descriptors, list), "invalid catalog descriptor list")
    descriptors = list(descriptors)
    directories = root.get("catalogDirectories", [])
    require(isinstance(directories, list), "invalid catalog directory list")
    for directory in directories:
        _, rows = artifact.referenced(directory)
        kind, low, high = directory["kind"], directory["fromKey"], directory["throughKey"]
        require(kind in ("geo", "code") and isinstance(low, str) and isinstance(high, str)
                and low <= high and isinstance(rows, list) and bool(rows), "invalid catalog directory range")
        for desc in rows:
            lookup = desc.get("prefix", desc["key"])
            require(desc["kind"] == kind and isinstance(lookup, str) and low <= lookup <= high,
                    "catalog descriptor outside directory range")
        descriptors.extend(rows)

    geo, code = {}, {}
    keys = set()
    for desc in descriptors:
        kind, key = desc["kind"], desc["key"]
        require(kind in ("geo", "code") and isinstance(key, str) and bool(key) and (kind, key) not in keys,
                "invalid or duplicate catalog shard")
        keys.add((kind, key))
        _, rows = artifact.referenced(desc)
        require(isinstance(rows, list) and bool(rows), "empty catalog shard")
        target = geo if kind == "geo" else code
        for row in rows:
            stop = stop_fields(row)
            lookup = desc.get("prefix", key)
            require(catalog_key(kind, stop, root["gridDivisor"]) == lookup, "stop in wrong catalog shard")
            require(stop["id"] not in target, "duplicate catalog stop")
            ref = row["stopManifest"]
            require(isinstance(ref, dict), "invalid stop manifest reference")
            target[stop["id"]] = (stop, ref)
    require(bool(geo), "empty schedule catalog")
    require(set(code) == {key for key, (stop, _) in geo.items() if stop["code"]},
            "code and geographic catalogs disagree")
    for key, entry in code.items():
        require(entry == geo[key], "code and geographic stop metadata disagree")
    return geo


def validate_part(part, descriptor, stop, all_stops, low, high):
    require(part["schemaVersion"] == 2 and stop_fields(part["stop"]) == stop, "schedule part stop mismatch")
    trips = unique_records(part["trips"], "trip")
    routes = unique_records(part["routes"], "route")
    services = part["services"]
    require(isinstance(services, dict), "invalid service calendar")
    for service, dates in services.items():
        require(isinstance(service, str) and bool(service) and isinstance(dates, list), "invalid service calendar")
        require(dates == sorted(set(dates)), "service dates must be sorted and unique")
        require(all(low <= canonical_day(d) <= high for d in dates), "service dates outside validity")
    day = descriptor.get("serviceDate")
    if day is not None:
        require(low <= canonical_day(day) <= high and descriptor.get("inactive") is not True,
                "invalid schedule part service date")
    bounded = "fromSeconds" in descriptor or "toSeconds" in descriptor
    if bounded:
        require(integer(descriptor.get("fromSeconds")) and integer(descriptor.get("toSeconds"))
                and descriptor["fromSeconds"] <= descriptor["toSeconds"], "invalid part time range")
    for trip in trips.values():
        require(trip["routeId"] in routes and trip["serviceId"] in services,
                "unresolved trip reference")
        require(trip["originStopId"] in all_stops and integer(trip["originDepartureSeconds"]),
                "invalid global trip origin")
        ambiguous = trip["originAmbiguousDates"]
        require(isinstance(ambiguous, list) and ambiguous == sorted(set(ambiguous))
                and all(low <= canonical_day(d) <= high for d in ambiguous), "invalid origin ambiguity dates")
        if day is not None:
            require(day in services[trip["serviceId"]], "trip inactive on part service date")
        if descriptor.get("inactive") is True:
            require(not services[trip["serviceId"]], "inactive part contains active service")
    rows = part["stopTimes"]
    require(isinstance(rows, list), "invalid stop-time list")
    for row in rows:
        require(row["stopId"] == stop["id"] and row["tripId"] in trips, "unresolved stop-time reference")
        require(integer(row["sequence"]) and integer(row["arrivalSeconds"])
                and integer(row["departureSeconds"]) and row["arrivalSeconds"] <= row["departureSeconds"],
                "invalid stop-time")
        require(type(row["pickupType"]) is int and row["pickupType"] in (0, 1, 2, 3)
                and type(row["dropOffType"]) is int and row["dropOffType"] in (0, 1, 2, 3),
                "invalid boarding rule")
        if bounded:
            require(descriptor["fromSeconds"] <= row["departureSeconds"] <= descriptor["toSeconds"],
                    "stop-time outside part time range")
        yield row


def validate(output, today, min_stops, min_rows):
    artifact = Artifact(output)
    _, root = artifact.read("manifest.json.gz")
    require(root["schemaVersion"] == 2 and root["timezone"] == TIMEZONE
            and integer(root["gridDivisor"], 1) and root["gridDivisor"] <= 64, "invalid root schema")
    stamp = datetime.fromisoformat(root["generatedAt"].replace("Z", "+00:00"))
    require(stamp.tzinfo is not None, "generation timestamp lacks timezone")
    low, high = canonical_day(root["validFrom"]), canonical_day(root["validThrough"])
    require(low <= today <= high, "schedule does not cover today's Israel service day")
    stops = catalogs(artifact, root)
    require(len(stops) >= min_stops, "too few stops")
    part_count = row_count = 0
    for stop, reference in stops.values():
        path, manifest = artifact.referenced(reference)
        require(manifest["schemaVersion"] == 2 and stop_fields(manifest["stop"]) == stop
                and all(manifest[k] == root[k] for k in HEADER), "stop manifest metadata mismatch")
        parts = manifest["parts"]
        require(isinstance(parts, list) and bool(parts), "stop manifest lacks schedule parts")
        unique_rows = {}
        for descriptor in parts:
            _, part = artifact.referenced(descriptor, path.parent)
            part_count += 1
            for row in validate_part(part, descriptor, stop, stops, low, high):
                key = (row["tripId"], row["stopId"], row["sequence"])
                values = (row["arrivalSeconds"], row["departureSeconds"], row["pickupType"], row["dropOffType"])
                require(key not in unique_rows or unique_rows[key] == values, "inconsistent repeated stop-time")
                unique_rows[key] = values
        # Date-split bundles can repeat the same scheduled source row on each
        # applicable service day. Count it once, not once per published copy.
        row_count += len(unique_rows)
    require(part_count > 0 and row_count >= min_rows, "empty or insufficient schedule")
    artifact.complete()
    sizes = [item[0] for item in artifact.seen.values()]
    return {"schemaVersion": 1, "stops": len(stops), "scheduleParts": part_count, "stopTimes": row_count,
            "files": len(sizes), "bytes": sum(sizes), "maxBytes": max(sizes),
            **{key: root[key] for key in HEADER}, "rootSha256": artifact.seen["manifest.json.gz"][1]}


def compare(stats, path):
    previous = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(previous, dict) and previous.get("schemaVersion", 1) == 1,
            "invalid previous stats schema")
    for key in (*COUNTS, "files", "bytes"):
        require(integer(previous.get(key), 1), "invalid previous coverage count")
    require(canonical_day(previous["validFrom"]) <= canonical_day(previous["validThrough"]),
            "invalid previous validity period")
    require(isinstance(previous["generatedAt"], str), "invalid previous generation time")
    for key in COUNTS:
        require(stats[key] * 5 >= previous[key] * 4, f"coverage decreased more than 20%: {key}")


def write_stats(output, stats):
    path = output / "build-stats.json"
    require(not path.is_symlink(), "unsafe build statistics path")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output,
                                         prefix=".stats-", delete=False) as file:
            temporary = Path(file.name)
            json.dump(stats, file, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--today", help="service date override for offline tests (YYYY-MM-DD)")
    policy = parser.add_mutually_exclusive_group(required=True)
    policy.add_argument("--previous", "--previous-stats", type=Path)
    policy.add_argument("--bootstrap", action="store_true")
    parser.add_argument("--min-stops", type=int, default=1)
    parser.add_argument("--min-rows", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        require(args.min_stops >= 1 and args.min_rows >= 1, "coverage thresholds must be positive")
        today = canonical_day(args.today) if args.today else datetime.now(ZoneInfo(TIMEZONE)).date()
        stats = validate(args.output, today, args.min_stops, args.min_rows)
        if args.previous is not None:
            compare(stats, args.previous)
        write_stats(args.output, stats)
    except (OSError, ValueError, KeyError, TypeError, EOFError, OverflowError) as exc:
        print(f"Publication refused: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(stats, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
