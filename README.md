# Israel transit schedules

A standalone, independent tool for converting the published Israeli public transport GTFS timetable into small, stop-specific schedule files for phone clients. It does not acquire vehicle locations or provide live arrival predictions.

## Data source

The input is the production GTFS archive published by Israel's Ministry of Transport and Road Safety / National Public Transport Authority:

- [Official GTFS specifications and source terms](https://www.gov.il/he/pages/gtfs_general_transit_feed_specifications)
- [Official production GTFS archive](https://gtfs.mot.gov.il/gtfsfiles/israel-public-transportation.zip)

The official page describes data for production applications. It does not state an explicit general redistribution license. Review the current source terms and attribution obligations before distributing an artifact; this independent service is not an official government service and does not imply government endorsement. See [NOTICE.md](NOTICE.md).

## Build locally

Requires Python 3.12 (standard library only), the official ZIP obtained separately, and sufficient local disk space. No key, account, or private application code is needed.

```sh
python -B -m unittest discover -s tools/tests -p 'test_*.py' -v
python -B tools/build_gtfs_index.py /path/to/official-gtfs.zip /tmp/internal-tiles --grid-divisor 32
python -B tools/build_gtfs_stop_index.py /tmp/internal-tiles /tmp/public-schedule --max-bytes 100000
python -B tools/verify_pages.py /tmp/public-schedule --bootstrap --min-stops 10000 --min-rows 1000000
```

The final command's `--bootstrap` is suitable for a deliberate first deployment or a local dry run with no prior published stats. For later public builds, instead use `--previous /path/to/previous-build-stats.json`. Coverage is evaluated in `Asia/Jerusalem`.

The ZIP and internal tile index are not published. Only the verified stop-index directory and its `build-stats.json` are deployed. Generated data does not belong in Git history.

## GitHub Pages rollout

1. In repository settings, select **GitHub Actions** as the Pages source. If the repository is not yet configured for Pages, configure it before running the workflow.
2. For the first-ever deployment only, manually dispatch **Daily transit schedule** with `bootstrap=true`. The authorized initial workflow push to main from the repository's verified README-only initial commit may also bootstrap. A missing prior `build-stats.json` is accepted only if the public prior URL returns HTTP 404 and one of these first-deployment conditions holds.
3. The daily scheduled workflow normally runs at 03:17 UTC. It reads the previous public coverage statistics, downloads the official feed once, builds and validates the schedule, then uploads and deploys the verified artifact. A failed download, missing coverage, broken checksum, oversized file, or major coverage decline stops deployment; prior Pages content is not replaced by that failed run.
4. For subsequent builds leave bootstrap off. The optional repository variable `PUBLIC_PAGES_BASE_URL` can point to the public HTTPS Pages base URL if needed; no credential is required. Check the first workflow's build and deployment durations against the configured timeout.

The build job has read-only source/Pages access; the separate deployment job has Pages write and OIDC token access. Runs do not cancel an active deployment.

## Client format

All schedule payloads are UTF-8 JSON in gzip files, capped at **100,000 compressed bytes** per file. `manifest.json.gz` is the entry point (schema version 2) and contains the validity period, service timezone, and catalog directory references. A catalog is an array of stop IDs, codes, names, coordinates, and stop-manifest descriptors.

The root lists direct `catalogs` for a small feed, or `catalogDirectories` pages by kind and inclusive lookup-key range for a larger feed. Directory page contents are catalog descriptors. Geo shards use grid tile IDs (`floor(latitude*gridDivisor)_floor(longitude*gridDivisor)`); code shards use the first three digits of the stop code. An oversized catalog shard may be split into subkeys with a shared `prefix`; fetch every matching directory page/shard. Each referenced file has its exact compressed byte count and SHA-256.

A stop manifest points to one or more schedule parts for that stop only. Oversized schedules are divided by service date and service-day departure time ranges (inclusive, including hours beyond 24). Retrieve every applicable part; never interpret overlapping time ranges as duplicate parts. Trips include the global origin stop, origin departure time and dates of ambiguous origins. Path snippets, when present, are conservative, local same-trip consecutive-sequence positions relative to the target scheduled departure time; absent segments are not inferred.

Timetables are scheduled data, not real-time information. Do not treat missing rows, outdated coverage, ambiguous origins, or incomplete path snippets as proof of a vehicle's location.
