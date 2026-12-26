#!/usr/bin/env python3
"""Build the regional GTFS index from a local GTFS ZIP (stdlib only).

Usage: python tools/build_gtfs_index.py feed.zip output-dir
       [--generated-at 2026-12-01T00:00:00Z] [--grid-divisor 16]

Each 1/grid-divisor-degree tile (default 0.25 degrees) contains only its local stops and stop-time rows, plus
the referenced trips, routes and complete service-day calendars. Each trip
includes its global first stop, scheduled departure and service dates on
which another trip on the same route has the same origin departure. Times are
seconds since the service day's midnight, including times beyond 24:00.
The manifest names and hashes the compressed bytes. No source is downloaded.

The large stop_times table is streamed into staged per-tile disk spools,
with a bounded number of open files, and compressed one tile at a time.
Only metadata and per-tile trip IDs are retained in memory. The manifest
includes a lightweight stop catalog for selecting tiles without reading them. The previous
index is left untouched unless all input validation and serialization succeed.
"""

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import os
import re
import shutil
import sys
import tempfile
import zipfile
from collections import Counter, defaultdict, OrderedDict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path


class InvalidFeed(ValueError):
    pass


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def unique(mapping, key, value, table):
    if not key or key in mapping:
        raise InvalidFeed(f"{table}: missing or duplicate identifier {key!r}")
    mapping[key] = value


@contextmanager
def table(archive, name, required):
    """Return a checked CSV iterator and a header-to-index mapping."""
    if name not in archive.namelist():
        raise InvalidFeed(f"missing required table: {name}")
    with archive.open(name) as raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as text:
        reader = csv.reader(text, strict=True)
        header = next(reader, None)
        if not header or len(set(header)) != len(header) or not set(required).issubset(header):
            raise InvalidFeed(f"{name}: invalid or incomplete CSV header")
        columns = {column: index for index, column in enumerate(header)}

        def rows():
            for row in reader:
                if not row:
                    continue
                if len(row) != len(header):
                    raise InvalidFeed(f"{name}:{reader.line_num}: wrong number of fields")
                yield row

        yield rows(), columns


def get(row, columns, column, default=""):
    return row[columns[column]] if column in columns else default


def day(value):
    if not re.fullmatch(r"[0-9]{8}", value):
        raise InvalidFeed("invalid service date")
    return date(int(value[:4]), int(value[4:6]), int(value[6:]))


def number(value, field, allowed=None, default=None):
    if value == "" and default is not None:
        return default
    if not value.isascii() or not value.isdecimal():
        raise InvalidFeed(f"invalid {field}: {value!r}")
    result = int(value)
    if allowed is not None and result not in allowed:
        raise InvalidFeed(f"invalid {field}: {value!r}")
    return result


@lru_cache(maxsize=100_000)
def seconds(value):
    if not re.fullmatch(r"[0-9]+:[0-9]{2}:[0-9]{2}", value):
        raise InvalidFeed(f"invalid GTFS time: {value!r}")
    hours, minutes, secs = map(int, value.split(":"))
    if minutes >= 60 or secs >= 60:
        raise InvalidFeed(f"invalid GTFS time: {value!r}")
    return hours * 3600 + minutes * 60 + secs


def agencies(archive):
    result = {}
    timezones = set()
    with table(archive, "agency.txt", ("agency_name", "agency_timezone")) as (rows, columns):
        for row in rows:
            name = get(row, columns, "agency_name")
            key = get(row, columns, "agency_id")
            if not name or key in result:
                raise InvalidFeed("agency.txt: invalid or duplicate agency")
            result[key] = name
            timezones.add(get(row, columns, "agency_timezone"))
    if len(timezones) != 1 or "" in timezones:
        raise InvalidFeed("agency.txt: expected one shared service timezone")
    if not result or (len(result) > 1 and "" in result):
        raise InvalidFeed("agency.txt: missing agency identifiers")
    return result, next(iter(timezones))


def stops(archive, grid_divisor):
    by_id = {}
    by_tile = defaultdict(list)
    code_tiles = defaultdict(set)
    with table(archive, "stops.txt", ("stop_id", "stop_name", "stop_lat", "stop_lon")) as (rows, columns):
        for row in rows:
            stop_id = get(row, columns, "stop_id")
            name = get(row, columns, "stop_name")
            lat, lon = (float(get(row, columns, key)) for key in ("stop_lat", "stop_lon"))
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise InvalidFeed("stops.txt: invalid stop coordinate")
            tile = f"{math.floor(lat * grid_divisor)}_{math.floor(lon * grid_divisor)}"
            code = get(row, columns, "stop_code")
            record = {"id": stop_id, "code": code, "name": name, "lat": lat, "lon": lon}
            unique(by_id, stop_id, (tile, compact(stop_id)), "stops.txt")
            by_tile[tile].append(record)
            if code:
                code_tiles[code].add(tile)
    if not by_id:
        raise InvalidFeed("stops.txt: no stops")
    return by_id, by_tile, code_tiles


def routes(archive, agency_names):
    result = {}
    with table(archive, "routes.txt", ("route_id", "route_short_name", "route_long_name", "route_type")) as (rows, columns):
        for row in rows:
            key = get(row, columns, "route_id")
            agency_id = get(row, columns, "agency_id")
            if not agency_id and len(agency_names) == 1:
                agency_id = next(iter(agency_names))
            if agency_id not in agency_names:
                raise InvalidFeed("routes.txt: unknown agency")
            line, name = (get(row, columns, column) for column in ("route_short_name", "route_long_name"))
            if not line and not name:
                raise InvalidFeed("routes.txt: missing route name")
            route_type = number(get(row, columns, "route_type"), "route_type")
            unique(result, key, {"id": key, "line": line, "name": name,
                                 "agency": agency_names[agency_id], "operatorId": agency_id,
                                 "type": route_type}, "routes.txt")
    if not result:
        raise InvalidFeed("routes.txt: no routes")
    return result


def service_dates(archive):
    services = {}
    bounds = []
    names = set(archive.namelist())
    weekdays = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    if "calendar.txt" in names:
        with table(archive, "calendar.txt", ("service_id", *weekdays, "start_date", "end_date")) as (rows, columns):
            for row in rows:
                key = get(row, columns, "service_id")
                start, end = (day(get(row, columns, field)) for field in ("start_date", "end_date"))
                if start > end:
                    raise InvalidFeed("calendar.txt: reversed date range")
                active = [number(get(row, columns, name), name, {0, 1}) for name in weekdays]
                bounds.extend((start, end))
                dates = {start + timedelta(days=i) for i in range((end - start).days + 1)
                         if active[(start.weekday() + i) % 7]}
                unique(services, key, dates, "calendar.txt")
    if "calendar_dates.txt" in names:
        exceptions = set()
        with table(archive, "calendar_dates.txt", ("service_id", "date", "exception_type")) as (rows, columns):
            for row in rows:
                key = get(row, columns, "service_id")
                when = day(get(row, columns, "date"))
                kind = number(get(row, columns, "exception_type"), "exception_type", {1, 2})
                if not key or (key, when) in exceptions:
                    raise InvalidFeed("calendar_dates.txt: missing service or duplicate exception")
                exceptions.add((key, when))
                bounds.append(when)
                dates = services.setdefault(key, set())
                if kind == 1:
                    dates.add(when)
                else:
                    dates.discard(when)
    if not bounds or not services:
        raise InvalidFeed("no service calendar data")
    return ({key: [value.isoformat() for value in sorted(values)] for key, values in services.items()},
            min(bounds).isoformat(), max(bounds).isoformat())


def trips(archive, route_map, services):
    result = {}
    with table(archive, "trips.txt", ("trip_id", "route_id", "service_id")) as (rows, columns):
        for row in rows:
            key, route, service = (get(row, columns, name) for name in ("trip_id", "route_id", "service_id"))
            if route not in route_map or service not in services:
                raise InvalidFeed("trips.txt: unknown route or service")
            direction = get(row, columns, "direction_id")
            direction = number(direction, "direction_id", {0, 1}) if direction else None
            unique(result, key, (route, service, get(row, columns, "trip_headsign"),
                                 direction, compact(key)), "trips.txt")
    if not result:
        raise InvalidFeed("trips.txt: no trips")
    return result


def origin_ambiguities(origins, trip_map, services):
    """Map only ambiguous trips to sorted dates, using the full national feed.

    GTFS route_id uniquely identifies its operator. For each route/start
    group, count identical service calendars once, then find dates present
    on at least two trips without generating the full trip-by-date matrix or
    comparing all trip pairs. Dates remain GTFS service days (including when
    origin departure seconds exceed 24 hours).
    """
    groups = defaultdict(list)
    for trip_id, (_, _, departure) in origins.items():
        groups[(trip_map[trip_id][0], departure)].append(trip_id)

    ambiguous = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        counts = Counter(trip_map[trip_id][1] for trip_id in members)
        seen, repeated = set(), set()
        for service_id, multiplicity in counts.items():
            dates = services[service_id]
            repeated.update(seen.intersection(dates))
            if multiplicity > 1:
                repeated.update(dates)
            seen.update(dates)
        if not repeated:
            continue
        by_service = {service_id: sorted(repeated.intersection(services[service_id]))
                      for service_id in counts}
        for trip_id in members:
            dates = by_service[trip_map[trip_id][1]]
            if dates:
                ambiguous[trip_id] = dates
    return ambiguous


class SpoolPool:
    """Bound open files even on a very fine grid or under a low OS FD limit."""

    def __init__(self, limit=64):
        self.limit = limit
        self.files = OrderedDict()

    def __enter__(self):
        return self

    def write(self, path, value):
        file = self.files.get(path)
        if file is None:
            if len(self.files) >= self.limit:
                _, oldest = self.files.popitem(last=False)
                oldest.close()
            self.files[path] = file = path.open("ab", buffering=64 * 1024)
        else:
            self.files.move_to_end(path)
        file.write(value)

    def __exit__(self, *args):
        while self.files:
            _, file = self.files.popitem()
            file.close()


class TileWriter:
    def __init__(self, directory, tile, spools):
        self.path = directory / f"tile_{tile}.json.gz"
        self.spool = directory / ".rows" / f"{tile}.tmp"
        self.pool = spools
        self.first = True
        self.trips = set()

    def append(self, trip, trip_json, stop_json, arrival, departure, sequence, pickup, dropoff):
        self.trips.add(trip)
        prefix = "" if self.first else ","
        self.first = False
        # IDs were serialized with json.dumps when reading metadata. All remaining
        # values are validated integers, so the hot loop need not allocate a dict.
        value = (f'{prefix}{{"tripId":{trip_json},"stopId":{stop_json},'
                 f'"arrivalSeconds":{arrival},"departureSeconds":{departure},'
                 f'"sequence":{sequence},"pickupType":{pickup},"dropOffType":{dropoff}}}')
        self.pool.write(self.spool, value.encode("utf-8"))

    def finish(self, fields):
        # A single standard gzip member, irrespective of how many times this
        # tile's spool was evicted and reopened during streaming.
        with self.path.open("wb") as raw, gzip.GzipFile(
            filename="", fileobj=raw, mode="wb", compresslevel=6, mtime=0
        ) as stream:
            stream.write(b'{"stopTimes":[')
            if self.spool.exists():
                with self.spool.open("rb") as rows:
                    shutil.copyfileobj(rows, stream, length=1024 * 1024)
                self.spool.unlink()
            stream.write(b"]")
            for key, value in fields.items():
                stream.write(("," + compact(key) + ":" + compact(value)).encode("utf-8"))
            stream.write(b"}")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def build(source, directory, generated_at, grid_divisor):
    with zipfile.ZipFile(source) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise InvalidFeed("duplicate ZIP member names")
        stop_map, tile_stops, code_tiles = stops(archive, grid_divisor)
        agency_names, service_timezone = agencies(archive)
        route_map = routes(archive, agency_names)
        services, valid_from, valid_through = service_dates(archive)
        trip_map = trips(archive, route_map, services)
        header = {"schemaVersion": 1, "generatedAt": generated_at,
                  "validFrom": valid_from, "validThrough": valid_through,
                  "gridDivisor": grid_divisor, "timezone": service_timezone}
        writers = {}
        # One global origin per trip, independent of tile and CSV row order.
        origins = {}
        count = 0
        # Keep a bounded number of open tile spools and never accumulate stop
        # times in memory. Each spool is compressed into one gzip member.
        rows_dir = directory / ".rows"
        rows_dir.mkdir()
        with SpoolPool() as spools:
            with table(archive, "stop_times.txt", ("trip_id", "arrival_time", "departure_time",
                                                    "stop_id", "stop_sequence")) as (rows, columns):
                ti, ai, di, si, qi = (columns[key] for key in ("trip_id", "arrival_time",
                                                             "departure_time", "stop_id", "stop_sequence"))
                pi, oi = columns.get("pickup_type"), columns.get("drop_off_type")
                for row in rows:
                    trip_id, stop_id = row[ti], row[si]
                    trip, stop = trip_map.get(trip_id), stop_map.get(stop_id)
                    if trip is None or stop is None:
                        raise InvalidFeed("stop_times.txt: unknown trip or stop")
                    arrival, departure = seconds(row[ai]), seconds(row[di])
                    if departure < arrival:
                        raise InvalidFeed("stop_times.txt: departure before arrival")
                    sequence = number(row[qi], "stop_sequence")
                    origin = origins.get(trip_id)
                    if origin is None or sequence < origin[0]:
                        origins[trip_id] = (sequence, stop_id, departure)
                    pickup = number(row[pi], "pickup_type", {0, 1, 2, 3}, 0) if pi is not None else 0
                    dropoff = number(row[oi], "drop_off_type", {0, 1, 2, 3}, 0) if oi is not None else 0
                    tile, stop_json = stop
                    writer = writers.get(tile)
                    if writer is None:
                        writer = writers[tile] = TileWriter(directory, tile, spools)
                    writer.append(trip_id, trip[4], stop_json, arrival, departure, sequence, pickup, dropoff)
                    count += 1
        if not count:
            raise InvalidFeed("stop_times.txt: no stop times")
        ambiguous = origin_ambiguities(origins, trip_map, services)
        for tile, local_stops in sorted(tile_stops.items()):
            writer = writers.get(tile)
            if writer is None:
                writer = writers[tile] = TileWriter(directory, tile, spools)
            local_trips = []
            route_ids, service_ids = set(), set()
            for trip_id in sorted(writer.trips):
                route, service, headsign, direction, _ = trip_map[trip_id]
                _, origin_stop, origin_departure = origins[trip_id]
                route_ids.add(route)
                service_ids.add(service)
                local_trips.append({"id": trip_id, "routeId": route, "serviceId": service,
                                    "headsign": headsign, "directionId": direction,
                                    "originStopId": origin_stop,
                                    "originDepartureSeconds": origin_departure,
                                    "originAmbiguousDates": ambiguous.get(trip_id, [])})
            writer.finish({**header, "tileId": tile, "stops": local_stops,
                           "routes": [route_map[key] for key in sorted(route_ids)],
                           "trips": local_trips,
                           "services": {key: services[key] for key in sorted(service_ids)}})
        rows_dir.rmdir()
        parts = [{"tileId": tile, "file": writer.path.name, "sizeBytes": writer.path.stat().st_size,
                  "sha256": sha256(writer.path)} for tile, writer in sorted(writers.items())]
        manifest = {**header, "parts": parts, "stopTiles": {
            code: sorted(tiles) for code, tiles in sorted(code_tiles.items())},
                    "stopCatalog": [{**stop, "tileId": tile}
                                    for tile, local in sorted(tile_stops.items()) for stop in local]}
        (directory / "manifest.json").write_text(compact(manifest) + "\n", encoding="utf-8")
        return count, len(stop_map), len(parts), len(ambiguous), sum(map(len, ambiguous.values()))


def publish(source, destination, generated_at, grid_divisor):
    source = source.resolve(strict=True)
    destination = destination.absolute()
    if destination.is_symlink() or destination.resolve() == source or destination.resolve() in source.parents:
        raise InvalidFeed("output must not be a symlink or contain the source")
    if destination.exists() and (not destination.is_dir() or
                                 (any(destination.iterdir()) and not (destination / "manifest.json").is_file())):
        raise InvalidFeed("refusing to replace an unrelated output path")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{destination.name}-build-", dir=destination.parent) as temporary:
        root = Path(temporary)
        staged = root / "index"
        staged.mkdir()
        counts = build(source, staged, generated_at, grid_divisor)
        backup = root / "previous"
        if destination.exists():
            os.replace(destination, backup)
        try:
            os.replace(staged, destination)
        except BaseException:
            if backup.exists():
                os.replace(backup, destination)
            raise
        return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="local GTFS ZIP")
    parser.add_argument("output", type=Path, help="directory for the generated manifest and tiles")
    parser.add_argument("--generated-at", default=datetime.now(timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z"), help="UTC ISO-8601 generation time")
    parser.add_argument("--grid-divisor", type=int, default=4,
                        help="tiles per degree, 1 to 64 (default 4)")
    args = parser.parse_args(argv)
    try:
        if not 1 <= args.grid_divisor <= 64:
            raise InvalidFeed("grid-divisor must be between 1 and 64")
        stamp = datetime.fromisoformat(args.generated_at.replace("Z", "+00:00"))
        if stamp.utcoffset() != timedelta(0):
            raise InvalidFeed("generated-at must specify UTC")
        counts = publish(args.source, args.output, args.generated_at, args.grid_divisor)
    except (OSError, ValueError, csv.Error, zipfile.BadZipFile, OverflowError) as exc:
        print(f"GTFS index not built: {exc}", file=sys.stderr)
        return 1
    print(f"Built {counts[2]} tiles: {counts[1]} stops, {counts[0]} stop times.")
    print(f"Ambiguous origins: {counts[3]} trips, {counts[4]} trip-dates.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
