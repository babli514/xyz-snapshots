# xyz-snapshots

Public snapshot of the Quebec open-data sources used by the Apify Actor
`quebec-b2b-contractor-registry`: the RBQ active-license list, the SEAO monthly
public-contract files and the RENA register.

The Actor downloads the snapshot from GitHub Releases instead of Données Québec, so a run
starts in seconds instead of waiting several minutes for the source servers. If the snapshot
is missing or stale, the Actor falls back to the live sources automatically.

## How it refreshes

`.github/workflows/refresh.yml` runs **every day at 06:00 UTC** (and on manual dispatch):

1. Downloads the RBQ zip and rebuilds `rbq.zip` (always fresh). It also parses the zip into
   `rbq-licences.json.gz` (grouped licences, no per-run filters) with the same parse-all code
   as the Actor; when the zip SHA-256 and parser version match the previous manifest, the
   existing parsed asset is reused.
2. Lists the last 36 monthly SEAO files on Données Québec. A month already present in the
   previous manifest is reused as-is; only new months are downloaded and parsed. It then
   builds the pre-merged `seao-window-Nm.json.gz` files (3, 6, 12, 24, 36 months) from the
   monthly aggregates; a window whose months are unchanged is reused as-is.
3. Checks the RENA resource's `last_modified`. The RENA index is rebuilt only when the
   source file changed.
4. Uploads the new assets and `manifest.json` to the rolling `snapshot` release
   (`gh release upload --clobber`) and deletes assets the new manifest no longer references.

No secrets are needed: the workflow uses the automatic `GITHUB_TOKEN`.

## Assets

| Asset | Content |
|---|---|
| `manifest.json` | `schema`, `built_at`, and per section (`rbq`, `seao`, `rena`) the asset name, size, SHA-256 and `built_at`; `rbq` also has `parsed_asset`, `parsed_sha256`, `parsed_size`, `parsed_parser` and `parsed_source_sha256` |
| `rbq.zip` | RBQ active-license extract (raw zip from Données Québec) |
| `rbq-licences.json.gz` | pre-parsed RBQ licences grouped by licence number (all rows, before per-run filters), built by the Actor's parse-all step; `parsed_parser` is the parser version the Actor checks before using it |
| `seao-YYYYMM.json.gz` | per-month SEAO supplier aggregates keyed by NEQ (`bids`, `contracts_won`, `total_awarded_cad`, `last_award_date`, `buyers`, `recent_contracts`) |
| `seao-window-Nm.json.gz` | pre-merged, finalized SEAO profiles for the last N months (N = 3, 6, 12, 24, 36), identical to what the Actor builds by merging the monthly assets; listed in `seao.windows` with `months`, `period`, `parser` and checksums |
| `rena.json.gz` | RENA index keyed by NEQ |

Stable download URLs (no token required):

```
https://github.com/babli514/xyz-snapshots/releases/latest/download/manifest.json
https://github.com/babli514/xyz-snapshots/releases/latest/download/rbq.zip
https://github.com/babli514/xyz-snapshots/releases/latest/download/rbq-licences.json.gz
https://github.com/babli514/xyz-snapshots/releases/latest/download/seao-YYYYMM.json.gz
https://github.com/babli514/xyz-snapshots/releases/latest/download/seao-window-Nm.json.gz
https://github.com/babli514/xyz-snapshots/releases/latest/download/rena.json.gz
```

`manifest.json` has `"schema": 1`. The Actor ignores snapshots with a different schema and
falls back to the live sources, so bump the schema here and in the Actor together when the
asset format changes.

## Run locally

```bash
pip install httpx ijson
python build_snapshots.py --out dist
```

`--previous previous-manifest.json` reuses unchanged SEAO/RENA assets from an earlier manifest.

## Sources and licence

- Régie du bâtiment du Québec, *Liste des licences actives*, Données Québec, CC BY 4.0
- Secrétariat du Conseil du trésor, *SEAO*, Données Québec, CC BY 4.0
- Autorité des marchés publics, *RENA*, Données Québec, CC BY 4.0

Data is modified: fields renamed to English, rows grouped by licence, contracts aggregated by
supplier NEQ. This repository is not affiliated with or endorsed by these organizations.
