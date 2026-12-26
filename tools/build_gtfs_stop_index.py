#!/usr/bin/env python3
"""Convert a local schema-1 GTFS tile index into bounded schema-2 stop bundles.

Usage: python tools/build_gtfs_stop_index.py TILE_INDEX_DIR OUTPUT_DIR
       [--max-bytes 100000]

The complete tiles are internal build inputs; clients fetch only compressed
catalog shards, one stop manifest, and the stop-specific parts they need.
Files are deterministically gzip-compressed and every published reference
contains its exact compressed byte size and SHA-256 digest. All files,
including the root manifest, must fit the configured byte cap. When the
direct catalog descriptor list exceeds the cap, the root instead points to
small catalogDirectories pages by kind and inclusive lookup-key range; each
page contains the usual catalog descriptors. Clients fetch every matching page.

Oversized stop schedules split by active GTFS service day, then service-day
departure hour, then smaller row groups as necessary. Times do not wrap at
midnight. Bounds are inclusive; clients should fetch every matching part.
A stop-time path (when available) contains local consecutive same-trip
[latitude, longitude, seconds relative to target departure] points, including
the target at zero. No cross-tile links are inferred.
"""

import argparse
import gzip
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import defaultdict
from pathlib import Path


class InvalidIndex(ValueError):
    pass


HEADER = ("generatedAt", "validFrom", "validThrough", "timezone", "gridDivisor")
STOP_FIELDS = ("id", "code", "name", "lat", "lon")


def packed(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return gzip.compress(raw, compresslevel=6, mtime=0)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def source_file(root, descriptor):
    path = root / descriptor["file"]
    if not path.resolve().is_relative_to(root) or not path.is_file():
        raise InvalidIndex("invalid source part path")
    data = path.read_bytes()
    if len(data) != descriptor["sizeBytes"] or digest(data) != descriptor["sha256"]:
        raise InvalidIndex("source tile failed size or SHA-256 validation")
    return json.loads(gzip.decompress(data))


def write_payload(directory, relative, data, cap):
    if len(data) > cap:
        raise InvalidIndex(f"payload exceeds {cap} bytes: {relative} ({len(data)})")
    path = directory / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"file": relative, "sizeBytes": len(data), "sha256": digest(data)}


def put(directory, relative, value, cap):
    return write_payload(directory, relative, packed(value), cap)


def public_stop(record):
    return {key: record[key] for key in STOP_FIELDS}


def unique_by_id(rows, label):
    out = {}
    for row in rows:
        key = row["id"]
        if not isinstance(key, str) or not key or key in out:
            raise InvalidIndex(f"missing or duplicate {label} identifier")
        out[key] = row
    return out


def local_paths(by_trip, stops):
    """Add conservative local geometry without inferring missing sequences."""
    for rows in by_trip.values():
        if len(rows) < 2:
            continue
        rows.sort(key=lambda row: row["sequence"])
        for i, center in enumerate(rows):
            lo = hi = i
            while (lo > max(0, i - 3) and rows[lo]["sequence"] - rows[lo - 1]["sequence"] == 1
                   and rows[lo - 1]["departureSeconds"] <= rows[lo]["departureSeconds"]):
                lo -= 1
            while (hi < min(len(rows) - 1, i + 2) and rows[hi + 1]["sequence"] - rows[hi]["sequence"] == 1
                   and rows[hi]["departureSeconds"] <= rows[hi + 1]["departureSeconds"]):
                hi += 1
            if lo == hi:
                continue
            start = center["departureSeconds"]
            points = []
            for item in rows[lo:hi+1]:
                stop = stops[item["stopId"]]
                # The departure time is a consistent service-day timestamp, including 24+.
                points.append([stop["lat"], stop["lon"], item["departureSeconds"] - start])
            center["path"] = points


def bundles_for_stop(directory, header, stop, rows, trips, routes, services, cap):
    folder = "stops/" + digest(stop["id"].encode("utf-8"))
    parts = []

    def payload(selected, service_date=None):
        trip_ids = sorted({row["tripId"] for row in selected})
        matched = [trips[key] for key in trip_ids]
        route_ids = sorted({trip["routeId"] for trip in matched})
        service_ids = sorted({trip["serviceId"] for trip in matched})
        return packed({"schemaVersion": 2, "stop": stop,
                       "routes": [routes[key] for key in route_ids],
                       "trips": matched,
                       "services": {key: ([service_date] if service_date else services[key])
                                    for key in service_ids},
                       "stopTimes": selected})

    def emit(selected, compressed, service_date=None, bounded=False, inactive=False):
        filename = f"{folder}/part_{len(parts):04d}.json.gz"
        descriptor = write_payload(directory, filename, compressed, cap)
        if service_date is not None:
            descriptor["serviceDate"] = service_date
        if bounded and selected:
            descriptor["fromSeconds"] = selected[0]["departureSeconds"]
            descriptor["toSeconds"] = selected[-1]["departureSeconds"]
        if inactive:
            descriptor["inactive"] = True
        parts.append(descriptor)

    def split(selected, service_date=None, inactive=False):
        compressed = payload(selected, service_date)
        if len(compressed) <= cap:
            emit(selected, compressed, service_date, bounded=True, inactive=inactive)
            return
        if len(selected) < 2:
            raise InvalidIndex("a single stop-time and its metadata exceed the byte cap")
        middle = len(selected) // 2
        split(selected[:middle], service_date, inactive)
        split(selected[middle:], service_date, inactive)

    # Use stable row order across source CSV permutations and preserve GTFS times.
    rows.sort(key=lambda row: (row["departureSeconds"], row["tripId"], row["sequence"]))
    compressed = payload(rows)
    if len(compressed) <= cap:
        emit(rows, compressed)
    else:
        daily, inactive = defaultdict(list), []
        for row in rows:
            dates = services[trips[row["tripId"]]["serviceId"]]
            if not dates:
                inactive.append(row)
            for day in dates:
                daily[day].append(row)
        for day, selected in sorted(daily.items()):
            compressed = payload(selected, day)
            if len(compressed) <= cap:
                emit(selected, compressed, day, bounded=True)
                continue
            hours = defaultdict(list)
            for row in selected:
                hours[row["departureSeconds"] // 3600].append(row)
            for current in sorted(hours):
                split(hours[current], day)
        if inactive:
            # Preserve rows whose service calendar is empty without presenting
            # them as active on any date.
            split(inactive, inactive=True)
    manifest = {"schemaVersion": 2, **header, "stop": stop, "parts": parts}
    return put(directory, f"{folder}/manifest.json.gz", manifest, cap), len(parts)


def code_key(code):
    if not code:
        return None
    return code[:3] if re.fullmatch(r"[0-9]+", code) else "non-numeric"


def write_catalog(directory, kind, key, rows, cap):
    """Split unusually large shards by entry count; preserve lookup prefix."""
    compressed = packed(rows)
    if len(compressed) <= cap:
        return [{"kind": kind, "key": key,
                 **write_payload(directory, f"catalog/{kind}/{key}.json.gz", compressed, cap)}]

    chunks = []
    def partition(entries):
        data = packed(entries)
        if len(data) <= cap:
            chunks.append(data)
            return
        if len(entries) < 2:
            raise InvalidIndex("a single catalog entry exceeds the byte cap")
        middle = len(entries) // 2
        partition(entries[:middle])
        partition(entries[middle:])
    partition(rows)
    result = []
    for i, data in enumerate(chunks):
        subkey = f"{key}~{i:03d}"
        result.append({"kind": kind, "key": subkey, "prefix": key,
                       **write_payload(directory, f"catalog/{kind}/{subkey}.json.gz", data, cap)})
    return result


def write_root(directory, header, catalogs, cap):
    root = {"schemaVersion": 2, **header, "catalogs": catalogs}
    compressed = packed(root)
    if len(compressed) <= cap:
        write_payload(directory, "manifest.json.gz", compressed, cap)
        return
    # Hashes for thousands of shards cannot always fit in a single root.
    # Add an explicit small second-level directory, not an unbounded root.
    pages = []
    for kind in ("geo", "code"):
        entries = sorted((d for d in catalogs if d["kind"] == kind),
                         key=lambda d: (d.get("prefix", d["key"]), d["key"]))
        chunks = []
        def partition(rows):
            data = packed(rows)
            if len(data) <= cap:
                chunks.append((rows, data))
            elif len(rows) > 1:
                middle = len(rows) // 2
                partition(rows[:middle])
                partition(rows[middle:])
            else:
                raise InvalidIndex("a catalog descriptor exceeds the byte cap")
        for i in range(0, len(entries), 200):
            partition(entries[i:i+200])
        for i, (rows, data) in enumerate(chunks):
            pages.append({"kind": kind, "fromKey": rows[0].get("prefix", rows[0]["key"]),
                          "throughKey": rows[-1].get("prefix", rows[-1]["key"]),
                          **write_payload(directory, f"catalog/directory/{kind}_{i:03d}.json.gz", data, cap)})
    root["catalogs"] = []
    root["catalogDirectories"] = pages
    put(directory, "manifest.json.gz", root, cap)


def convert(source, directory, cap):
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    if manifest["schemaVersion"] != 1:
        raise InvalidIndex("expected schema-1 tile index")
    header = {key: manifest[key] for key in HEADER}
    catalog = unique_by_id(manifest["stopCatalog"], "catalog stop")
    code_groups = defaultdict(list)
    catalog_descriptors = []
    seen = set()
    part_count = path_count = row_count = 0
    tile_ids = set()
    for descriptor in manifest["parts"]:
        tile_id = descriptor["tileId"]
        if not isinstance(tile_id, str) or not re.fullmatch(r"-?[0-9]+_-?[0-9]+", tile_id) or tile_id in tile_ids:
            raise InvalidIndex("invalid or duplicate tile identifier")
        tile_ids.add(tile_id)
        tile = source_file(source, descriptor)
        if (tile["schemaVersion"] != 1 or tile["tileId"] != tile_id
                or any(tile[key] != value for key, value in header.items())):
            raise InvalidIndex("source tile metadata mismatch")
        stops = unique_by_id(tile["stops"], "stop")
        trips = unique_by_id(tile["trips"], "trip")
        routes = unique_by_id(tile["routes"], "route")
        services = tile["services"]
        by_stop, by_trip = defaultdict(list), defaultdict(list)
        for row in tile["stopTimes"]:
            stop_id, trip_id = row["stopId"], row["tripId"]
            if stop_id not in stops or trip_id not in trips:
                raise InvalidIndex("unresolved stop-time reference")
            trip = trips[trip_id]
            if trip["routeId"] not in routes or trip["serviceId"] not in services:
                raise InvalidIndex("unresolved trip reference")
            by_stop[stop_id].append(row)
            by_trip[trip_id].append(row)
        local_paths(by_trip, stops)
        row_count += len(tile["stopTimes"])
        path_count += sum("path" in row for row in tile["stopTimes"])
        del by_trip
        geo_rows = []
        for stop_id, raw_stop in sorted(stops.items()):
            stop = public_stop(raw_stop)
            expected = catalog.get(stop_id)
            if (stop_id in seen or expected is None or expected["tileId"] != tile_id
                    or public_stop(expected) != stop):
                raise InvalidIndex("source stop catalog mismatch")
            seen.add(stop_id)
            stop_manifest, num_parts = bundles_for_stop(directory, header, stop, by_stop.pop(stop_id, []),
                                                         trips, routes, services, cap)
            part_count += num_parts
            entry = {**stop, "stopManifest": stop_manifest}
            geo_rows.append(entry)
            key = code_key(stop["code"])
            if key is not None:
                code_groups[key].append(entry)
        catalog_descriptors.extend(write_catalog(directory, "geo", tile_id, geo_rows, cap))
        del tile, by_stop, stops, trips, routes, services
    if seen != set(catalog):
        raise InvalidIndex("tile index does not cover all stops in its catalog")
    for key, rows in sorted(code_groups.items()):
        catalog_descriptors.extend(write_catalog(directory, "code", key, sorted(rows, key=lambda row: row["id"]), cap))
    write_root(directory, header, catalog_descriptors, cap)
    return len(seen), part_count, len(catalog_descriptors), row_count, path_count


def publish(source, destination, cap):
    source = source.resolve(strict=True)
    destination = destination.absolute()
    if (not source.is_dir() or destination.is_symlink() or destination.resolve() == source
            or destination.resolve() in source.parents or source in destination.resolve().parents):
        raise InvalidIndex("output must be separate from the input directory")
    if destination.exists() and (not destination.is_dir() or
                                 (any(destination.iterdir()) and not (destination / "manifest.json.gz").is_file())):
        raise InvalidIndex("refusing to replace an unrelated output path")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{destination.name}-build-", dir=destination.parent) as temp:
        root = Path(temp)
        stage = root / "index"
        stage.mkdir()
        result = convert(source, stage, cap)
        backup = root / "previous"
        if destination.exists():
            os.replace(destination, backup)
        try:
            os.replace(stage, destination)
        except BaseException:
            if backup.exists():
                os.replace(backup, destination)
            raise
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--max-bytes", type=int, default=100000)
    args = parser.parse_args(argv)
    try:
        if not 1 <= args.max_bytes <= 100000:
            raise InvalidIndex("max-bytes must be between 1 and 100000")
        stops, parts, catalogs, rows, paths = publish(args.source, args.output, args.max_bytes)
    except (OSError, ValueError, KeyError, TypeError, EOFError) as exc:
        print(f"Stop index not built: {exc}", file=sys.stderr)
        return 1
    print(f"Built {stops} stops, {parts} schedule parts, {catalogs} catalog shards.")
    print(f"Source stop-times: {rows}; local consecutive path snippets: {paths}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
