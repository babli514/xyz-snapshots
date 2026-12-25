#!/usr/bin/env python3
"""Build the public snapshot assets for the Quebec RBQ Actor (RBQ, SEAO, RENA).

The snapshot is published as GitHub Release assets by .github/workflows/refresh.yml and read
by the Actor from https://github.com/babli514/xyz-snapshots/releases/latest/download/<asset>.

Assets:
  manifest.json          schema, per-section built_at, checksums and asset names
  rbq.zip                the RBQ active-license extract (rebuilt every run)
  rbq-licences.json.gz   pre-parsed, grouped RBQ licences (same parser as the Actor)
  seao-YYYYMM.json.gz    per-month SEAO supplier aggregates (rebuilt only when a new month appears)
  seao-window-Nm.json.gz pre-merged, finalized SEAO profiles for the last N months (N = 3, 6, 12, 24, 36)
  rena.json.gz           RENA index (rebuilt only when the source file changes)
"""
from __future__ import annotations

import argparse
import codecs
import csv
import gzip
import hashlib
import io
import json
import os
import re
import unicodedata
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Callable, Iterator

import httpx
import ijson

RBQ_CSV_ZIP_URL = (
    "https://www.donneesquebec.ca/recherche/dataset/755b45d6-7aee-46df-a216-748a0191c79f/"
    "resource/32f6ec46-85fd-45e9-945b-965d9235840a/download/rdl01_extractiondonneesouvertes.zip"
)
CKAN_PACKAGE_SHOW = "https://www.donneesquebec.ca/recherche/api/3/action/package_show"
SEAO_PACKAGE_ID = "systeme-electronique-dappel-doffres-seao"
RENA_PACKAGE_ID = "registre-des-entreprises-non-admissibles-aux-contrats-publics-rena"
MONTHLY_RE = re.compile(r"mensuel_(\d{8})_(\d{8})\.json", re.IGNORECASE)

SCHEMA = 1
PARSER = 2
WINDOW_PARSER = 1
WINDOW_SIZES = (3, 6, 12, 24, 36)
SEAO_MONTHS = 36
RECENT_AWARDS = 5
USER_AGENT = "xyz-snapshots/1.0 (Apify Actor snapshot builder)"
RELEASE_BASE = os.environ.get(
    "SNAPSHOT_RELEASE_BASE", "https://github.com/babli514/xyz-snapshots/releases/latest/download"
).strip().rstrip("/")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_gz_json(obj: Any, path: Path) -> None:
    payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    path.write_bytes(gzip.compress(payload, mtime=0))


def download_to_file(client: httpx.Client, url: str, path: Path) -> None:
    with client.stream("GET", url) as resp:
        resp.raise_for_status()
        with path.open("wb") as fh:
            for chunk in resp.iter_bytes(1 << 20):
                fh.write(chunk)


def package_resources(client: httpx.Client, package_id: str) -> list[dict[str, Any]]:
    resp = client.get(CKAN_PACKAGE_SHOW, params={"id": package_id})
    resp.raise_for_status()
    body = resp.json()
    if not body.get("success"):
        raise RuntimeError(f"CKAN package_show failed for {package_id}")
    return body["result"].get("resources") or []


def pick_seao_files(resources: list[dict[str, Any]], months: int) -> list[dict[str, str]]:
    """Most recent monthly SEAO files first, one per month."""
    found: dict[str, dict[str, str]] = {}
    for res in resources:
        url = str(res.get("url") or "")
        match = MONTHLY_RE.search(url) or MONTHLY_RE.search(str(res.get("name") or ""))
        if match and url:
            found[match.group(1)] = {
                "month": match.group(1)[:6],
                "start": match.group(1),
                "end": match.group(2),
                "url": url,
            }
    return [found[k] for k in sorted(found, reverse=True)[:months]]


def parse_seao_file(path: Path) -> dict[str, dict[str, Any]]:
    """Stream one SEAO (OCDS) monthly file into {neq: profile} (same shape the Actor caches)."""
    index: dict[str, dict[str, Any]] = {}
    seen: set = set()

    def _digits(value: Any) -> str:
        return "".join(ch for ch in str(value or "") if ch.isdigit())

    def _detail_neq(details: Any) -> str:
        # Older monthly files use "NEQ", newer ones "neq".
        for key, value in (details or {}).items():
            if str(key).lower() == "neq":
                return _digits(value)
        return ""

    def _amount(value: Any) -> float:
        try:
            return float((value or {}).get("amount") or (value or {}).get("totalAmount") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _profile(neq: str) -> dict[str, Any]:
        return index.setdefault(neq, {
            "bids": 0, "contracts_won": 0, "total_awarded_cad": 0.0,
            "last_award_date": "", "buyers": {}, "recent_contracts": [],
        })

    with path.open("rb") as fh:
        for rel in ijson.items(fh, "releases.item", use_float=True):
            ocid = rel.get("ocid") or rel.get("id") or ""

            party_neq: dict[Any, str] = {}
            for party in rel.get("parties") or []:
                roles = party.get("roles") or []
                if "supplier" not in roles and "tenderer" not in roles:
                    continue
                neq = _detail_neq(party.get("details"))
                if len(neq) != 10 and str(party.get("id", "")).startswith("FO-"):
                    neq = _digits(party["id"])
                if len(neq) == 10:
                    party_neq[party.get("id")] = neq

            buyer = (rel.get("buyer") or {}).get("name") or ""
            tender = rel.get("tender") or {}
            title = tender.get("title") or ""
            method = tender.get("procurementMethodDetails") or ""

            for tenderer in tender.get("tenderers") or []:
                neq = party_neq.get(tenderer.get("id")) or _digits(tenderer.get("id"))
                if len(neq) != 10:
                    continue
                key = ("bid", ocid, neq)
                if key in seen:
                    continue
                seen.add(key)
                _profile(neq)["bids"] += 1

            for award in rel.get("awards") or []:
                amount = _amount(award.get("value"))
                date = str(award.get("date") or "")[:10]
                for supplier in award.get("suppliers") or []:
                    neq = party_neq.get(supplier.get("id")) or _digits(supplier.get("id"))
                    if len(neq) != 10:
                        continue
                    key = ("award", ocid, award.get("id"), neq)
                    if key in seen:
                        continue
                    seen.add(key)
                    prof = _profile(neq)
                    prof["contracts_won"] += 1
                    prof["total_awarded_cad"] += amount
                    if date > prof["last_award_date"]:
                        prof["last_award_date"] = date
                    if buyer:
                        prof["buyers"][buyer] = prof["buyers"].get(buyer, 0) + 1
                    prof["recent_contracts"].append({
                        "ocid": ocid, "date": date, "amount_cad": amount,
                        "buyer": buyer, "title": title, "method": method,
                    })

    for prof in index.values():
        prof["total_awarded_cad"] = round(prof["total_awarded_cad"], 2)
        prof["recent_contracts"] = sorted(
            prof["recent_contracts"], key=lambda c: c["date"], reverse=True
        )[:RECENT_AWARDS]
    return index


def parse_rena_json(path: Path) -> dict[str, list[dict[str, str]]]:
    """Read RENA from its official JSON file. Returns {neq: [entries]}."""
    index: dict[str, list[dict[str, str]]] = {}
    for prefix in ("rena.inscription.item", "inscription.item", "item"):
        with path.open("rb") as fh:
            try:
                for row in ijson.items(fh, prefix):
                    if not isinstance(row, dict):
                        continue
                    neq = "".join(ch for ch in str(row.get("NEQ") or "") if ch.isdigit())
                    if len(neq) != 10:
                        continue
                    index.setdefault(neq, []).append({
                        "company_name": str(row.get("Nom_entreprise") or "").strip(),
                        "registered_on": str(row.get("Inscription_registre") or ""),
                        "ineligible_until": str(row.get("Fin_inadmissibilite") or ""),
                        "decision": str(row.get("Decision_AMP") or "").strip(),
                        "offence": str(row.get("Infraction") or "").strip(),
                        "category": str(row.get("Categorie") or "").strip(),
                    })
            except ijson.JSONError:
                continue
        if index:
            break
    return index


# --- RBQ parse-all: copied verbatim from the Actor's src/utils.py and src/main.py ---
# The parsed asset must be identical to what the Actor builds locally from rbq.zip.
csv.field_size_limit(10_000_000)


def fold(text: Any) -> str:
    """Lowercase, strip accents, normalize apostrophes and whitespace."""
    s = str(text or "").replace("\u2019", "'").replace("\ufeff", "")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).strip().lower()


def digits(text: Any) -> str:
    return re.sub(r"\D", "", str(text or ""))


def _detect_encoding(sample: bytes) -> str:
    try:
        codecs.getincrementaldecoder("utf-8")().decode(sample, final=False)
        return "utf-8-sig"
    except UnicodeDecodeError:
        return "cp1252"


def _sniff_delimiter(sample_text: str) -> str:
    try:
        return csv.Sniffer().sniff(sample_text, delimiters=",;|\t").delimiter
    except csv.Error:
        return ","


def _iter_csv_stream(open_fn: Callable[[], IO[bytes]]) -> Iterator[dict[str, str]]:
    with open_fn() as raw:
        sample = raw.read(65536)
    encoding = _detect_encoding(sample)
    delimiter = _sniff_delimiter(sample.decode(encoding, errors="ignore"))
    folded: dict[str, str] = {}
    with open_fn() as raw, io.TextIOWrapper(raw, encoding=encoding, errors="replace", newline="") as text:
        for row in csv.DictReader(text, delimiter=delimiter):
            out: dict[str, str] = {}
            for k, v in row.items():
                if k and isinstance(v, (str, type(None))):
                    key = folded.get(k)
                    if key is None:
                        key = folded[k] = fold(k)
                    out[key] = (v or "").strip()
            yield out


def iter_csv_rows(path: Path) -> Iterator[dict[str, str]]:
    """Yield rows with folded (accent-free, lowercase) column names from a CSV or a zipped CSV."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            members = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if not members:
                raise ValueError(f"No CSV inside {path.name}: {zf.namelist()[:10]}")
            yield from _iter_csv_stream(lambda: zf.open(members[0]))
    else:
        yield from _iter_csv_stream(lambda: path.open("rb"))


POSTAL_RE = re.compile(r"\b([A-Z]\d[A-Z])\s?(\d[A-Z]\d)\b")


def parse_amount(text: str) -> float | None:
    cleaned = re.sub(r"[\s\u00a0$]", "", text or "").replace(",", ".")
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def parse_int(text: str) -> int | None:
    d = digits(text)
    return int(d) if d else None


def new_license(row: dict[str, str]) -> dict[str, Any]:
    address = row.get("adresse", "")
    postal = POSTAL_RE.findall(address.upper())
    region = row.get("code de region administrative", "")
    return {
        "license_number": row.get("numero de licence", ""),
        "neq": digits(row.get("neq")),
        "company_name": row.get("nom de l'intervenant", ""),
        "other_names": set(),
        "legal_status": row.get("statut juridique", ""),
        "license_status": row.get("statut de la licence", ""),
        "license_type": row.get("type de licence", ""),
        "issue_date": row.get("date de delivrance", ""),
        "annual_payment_date": row.get("date du paiement annuel", ""),
        "categories": set(),
        "subclasses": set(),
        "authorized_subclass_count": parse_int(row.get("nombre de sous-categorie autorisees", "")),
        "restriction": row.get("restriction", ""),
        "restriction_start": row.get("date de debut de la restriction", ""),
        "restriction_end": row.get("date de fin de la restriction", ""),
        "bond_provider": row.get("association ou compagnie fournissant le cautionnement", ""),
        "bond_amount_cad": parse_amount(row.get("montant de la caution", "")),
        "issuing_body": row.get("mandataire", ""),
        "email": row.get("courriel", ""),
        "phone": digits(row.get("numero de telephone")),
        "address": address,
        "postal_code": f"{postal[-1][0]} {postal[-1][1]}" if postal else "",
        "municipality": row.get("municipalite", ""),
        "region_code": region.zfill(2) if region.isdigit() else region,
        "region_name": row.get("region administrative", ""),
    }


RBQ_BASE_FIELDS = (
    "license_number",
    "neq",
    "company_name",
    "legal_status",
    "license_status",
    "license_type",
    "issue_date",
    "annual_payment_date",
    "authorized_subclass_count",
    "restriction",
    "restriction_start",
    "restriction_end",
    "bond_provider",
    "bond_amount_cad",
    "issuing_body",
    "email",
    "phone",
    "address",
    "postal_code",
    "municipality",
    "region_code",
    "region_name",
)
RBQ_PARSED_PARSER = 1
RBQ_PARSED_ASSET = "rbq-licences.json.gz"


def parse_rbq_all(path: Path) -> dict[str, Any]:
    """Parse the whole file into grouped licence records, before any per-run filters."""
    licenses: list[list[list[Any]]] = []
    by_number: dict[str, list[list[Any]]] = {}
    all_neqs: set[str] = set()
    checked = False
    for row in iter_csv_rows(path):
        if not checked:
            if "numero de licence" not in row:
                raise RuntimeError(f"Unexpected RBQ columns: {sorted(row)[:30]}")
            checked = True
        number = row.get("numero de licence", "")
        if not number:
            continue
        neq = digits(row.get("neq"))
        if neq:
            all_neqs.add(neq)
        status = row.get("statut de la licence", "")
        region = row.get("code de region administrative", "")
        groups = by_number.get(number)
        if groups is None:
            groups = by_number[number] = []
            licenses.append(groups)
        group = None
        for candidate in groups:
            if candidate[0] == status and candidate[1] == region:
                group = candidate
                break
        if group is None:
            lic = new_license(row)
            base = [lic[field] for field in RBQ_BASE_FIELDS]
            group = [status, region, base, [], [], []]
            groups.append(group)
        for index, column in ((3, "sous-categories"), (4, "categorie"), (5, "autre nom")):
            value = row.get(column, "")
            if value:
                group[index].append(value)
    for groups in licenses:
        for group in groups:
            group[3] = sorted(set(group[3]))
            group[4] = sorted(set(group[4]))
            group[5] = sorted(set(group[5]))
    return {
        "parser": RBQ_PARSED_PARSER,
        "total_licenses": len(licenses),
        "neqs": sorted(all_neqs),
        "fields": list(RBQ_BASE_FIELDS),
        "licenses": licenses,
    }
# --- end of verbatim RBQ parse-all copy ---


def build_rbq(client: httpx.Client, out: Path, previous: dict[str, Any]) -> dict[str, Any]:
    path = out / "rbq.zip"
    download_to_file(client, RBQ_CSV_ZIP_URL, path)
    sha = sha256_file(path)
    entry: dict[str, Any] = {
        "built_at": now_iso(),
        "asset": "rbq.zip",
        "sha256": sha,
        "size": path.stat().st_size,
        "source_url": RBQ_CSV_ZIP_URL,
    }
    prev = previous.get("rbq") if isinstance(previous, dict) else None
    if (
        isinstance(prev, dict)
        and prev.get("sha256") == sha
        and prev.get("parsed_asset") == RBQ_PARSED_ASSET
        and prev.get("parsed_parser") == RBQ_PARSED_PARSER
        and prev.get("parsed_sha256")
        and (prev.get("parsed_size") or 0) > 0
    ):
        entry.update({
            "parsed_asset": prev["parsed_asset"],
            "parsed_sha256": prev["parsed_sha256"],
            "parsed_size": prev["parsed_size"],
            "parsed_parser": prev["parsed_parser"],
            "parsed_source_sha256": prev.get("parsed_source_sha256", sha),
            "parsed_built_at": prev.get("parsed_built_at") or prev.get("built_at") or now_iso(),
        })
        print(f"  {RBQ_PARSED_ASSET} unchanged (zip sha matches previous manifest)")
        return entry

    parsed = parse_rbq_all(path)
    parsed_path = out / RBQ_PARSED_ASSET
    write_gz_json(parsed, parsed_path)
    entry.update({
        "parsed_asset": RBQ_PARSED_ASSET,
        "parsed_sha256": sha256_file(parsed_path),
        "parsed_size": parsed_path.stat().st_size,
        "parsed_parser": RBQ_PARSED_PARSER,
        "parsed_source_sha256": sha,
        "parsed_built_at": now_iso(),
    })
    print(
        f"  {RBQ_PARSED_ASSET} {parsed_path.stat().st_size / 1e6:.1f} MB "
        f"({parsed['total_licenses']:,} licences)"
    )
    return entry


def build_seao(
    client: httpx.Client, out: Path, previous: dict[str, Any], months: int = SEAO_MONTHS
) -> tuple[dict[str, Any], int, dict[str, dict[str, Any]]]:
    files = pick_seao_files(package_resources(client, SEAO_PACKAGE_ID), months)
    if not files:
        raise RuntimeError("No monthly SEAO files found in the package.")

    prev_months: dict[str, dict[str, Any]] = {}
    prev_seao = previous.get("seao") if isinstance(previous, dict) else None
    if isinstance(prev_seao, dict):
        for entry in prev_seao.get("months") or []:
            if isinstance(entry, dict) and entry.get("month"):
                prev_months[str(entry["month"])] = entry

    entries: list[dict[str, Any]] = []
    parsed: dict[str, dict[str, Any]] = {}
    rebuilt = 0
    for item in files:
        month = item["month"]
        prev = prev_months.get(month)
        if (
            prev
            and prev.get("asset")
            and prev.get("parser") == PARSER
            and (prev.get("size") or 0) > 0
            and prev.get("source_url") == item["url"]
            and prev.get("start") == item["start"]
            and prev.get("end") == item["end"]
        ):
            entries.append(prev)  # asset already in the release
            continue

        asset = f"seao-{month}.json.gz"
        tmp = out / f".seao-{month}.json"
        download_to_file(client, item["url"], tmp)
        try:
            index = parse_seao_file(tmp)
        finally:
            tmp.unlink(missing_ok=True)
        write_gz_json(index, out / asset)
        entries.append({
            "month": month,
            "start": item["start"],
            "end": item["end"],
            "asset": asset,
            "sha256": sha256_file(out / asset),
            "size": (out / asset).stat().st_size,
            "built_at": now_iso(),
            "source_url": item["url"],
            "parser": PARSER,
        })
        parsed[month] = index
        rebuilt += 1
        print(f"  SEAO {month}: {len(index):,} suppliers")

    entries.sort(key=lambda m: str(m["month"]), reverse=True)
    return {
        "built_at": now_iso(),
        "period": f"{entries[-1]['start']}-{entries[0]['end']}",
        "months": entries,
    }, rebuilt, parsed


def read_gz_json(path: Path) -> Any:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def merge_seao_indexes(indexes: list[dict[str, dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    """Sum per-month SEAO profiles (raw shape: buyers dict, recent_contracts list).

    Copied verbatim from the Actor's src/enrichment.py (_merge_seao_indexes) so the
    pre-merged windows are identical to what the Actor builds from the monthly assets.
    """
    merged: dict[str, dict[str, Any]] = {}
    for index in indexes:
        for neq, prof in index.items():
            cur = merged.get(neq)
            if cur is None:
                merged[neq] = {
                    "bids": int(prof.get("bids") or 0),
                    "contracts_won": int(prof.get("contracts_won") or 0),
                    "total_awarded_cad": float(prof.get("total_awarded_cad") or 0.0),
                    "last_award_date": str(prof.get("last_award_date") or ""),
                    "buyers": dict(prof.get("buyers") or {}),
                    "recent_contracts": list(prof.get("recent_contracts") or []),
                }
                continue
            cur["bids"] += int(prof.get("bids") or 0)
            cur["contracts_won"] += int(prof.get("contracts_won") or 0)
            cur["total_awarded_cad"] += float(prof.get("total_awarded_cad") or 0.0)
            if str(prof.get("last_award_date") or "") > cur["last_award_date"]:
                cur["last_award_date"] = str(prof.get("last_award_date") or "")
            for buyer, count in (prof.get("buyers") or {}).items():
                cur["buyers"][buyer] = cur["buyers"].get(buyer, 0) + int(count or 0)
            cur["recent_contracts"].extend(prof.get("recent_contracts") or [])
    return merged


def finalize_seao(index: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Cleans up the profiles after all files are merged.

    Copied verbatim from the Actor's src/enrichment.py (_finalize_seao).
    """
    for prof in index.values():
        prof["total_awarded_cad"] = round(prof["total_awarded_cad"], 2)
        prof["top_buyers"] = [b for b, _ in sorted(prof.pop("buyers").items(),
                                                   key=lambda kv: -kv[1])[:5]]
        prof["recent_contracts"] = sorted(prof["recent_contracts"],
                                          key=lambda c: c["date"], reverse=True)[:5]
    return index


def _load_month_index(
    client: httpx.Client,
    out: Path,
    entry: dict[str, Any],
    parsed: dict[str, dict[str, Any]],
    cache: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Month index from this run's parse, the local out folder, or the previous release."""
    month = str(entry["month"])
    if month in cache:
        return cache[month]
    if month in parsed:
        cache[month] = parsed[month]
        return cache[month]
    asset = str(entry.get("asset") or "")
    local = out / asset
    if asset and local.exists() and sha256_file(local) == entry.get("sha256"):
        index = read_gz_json(local)
    else:
        tmp = out / f".{asset}"
        download_to_file(client, f"{RELEASE_BASE}/{asset}", tmp)
        try:
            if entry.get("sha256") and sha256_file(tmp) != entry["sha256"]:
                raise RuntimeError(f"checksum mismatch for {asset}")
            index = read_gz_json(tmp)
        finally:
            tmp.unlink(missing_ok=True)
    cache[month] = index
    return index


def build_windows(
    client: httpx.Client,
    out: Path,
    previous: dict[str, Any],
    entries: list[dict[str, Any]],
    parsed: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Pre-merged, finalized SEAO profiles for the last N months (most recent first)."""
    prev_windows: dict[int, dict[str, Any]] = {}
    prev_seao = previous.get("seao") if isinstance(previous, dict) else None
    if isinstance(prev_seao, dict):
        for win in prev_seao.get("windows") or []:
            if isinstance(win, dict) and isinstance(win.get("months"), int):
                prev_windows[win["months"]] = win

    cache: dict[str, dict[str, Any]] = {}
    windows: list[dict[str, Any]] = []
    for size in WINDOW_SIZES:
        if len(entries) < size:
            continue
        window_months = entries[:size]
        month_list = [str(m["month"]) for m in window_months]
        sig = hashlib.sha256(
            "|".join(f"{m['month']}:{m.get('sha256')}" for m in window_months).encode()
        ).hexdigest()
        prev = prev_windows.get(size)
        if (
            prev
            and prev.get("asset")
            and prev.get("parser") == WINDOW_PARSER
            and (prev.get("size") or 0) > 0
            and prev.get("month_list") == month_list
            and prev.get("months_sha256") == sig
        ):
            windows.append(prev)  # asset already in the release
            continue

        try:
            indexes = [
                _load_month_index(client, out, m, parsed, cache) for m in window_months
            ]
        except Exception as exc:
            print(f"  WARNING: skipping SEAO window {size}m: {exc}")
            continue
        merged = finalize_seao(merge_seao_indexes(indexes))
        asset = f"seao-window-{size}m.json.gz"
        write_gz_json(merged, out / asset)
        windows.append({
            "months": size,
            "period": f"{window_months[-1]['start']}-{window_months[0]['end']}",
            "asset": asset,
            "sha256": sha256_file(out / asset),
            "size": (out / asset).stat().st_size,
            "built_at": now_iso(),
            "parser": WINDOW_PARSER,
            "month_list": month_list,
            "months_sha256": sig,
            "suppliers": len(merged),
        })
        print(f"  SEAO window {size}m: {len(merged):,} suppliers, {(out / asset).stat().st_size / 1e6:.2f} MB")
    return windows


def build_rena(client: httpx.Client, out: Path, previous: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    resources = package_resources(client, RENA_PACKAGE_ID)
    resource = next(
        (r for r in resources
         if str(r.get("format") or "").lower() == "json"
         or str(r.get("url") or "").lower().endswith(".json")),
        None,
    )
    if not resource:
        raise RuntimeError("No JSON resource found in the RENA package.")
    url = str(resource["url"])
    modified = str(resource.get("last_modified") or resource.get("created") or "")

    prev = previous.get("rena") if isinstance(previous, dict) else None
    if (
        isinstance(prev, dict)
        and prev.get("asset")
        and prev.get("parser") == PARSER
        and (prev.get("size") or 0) > 0
        and prev.get("source_url") == url
        and prev.get("source_modified") == modified
    ):
        return {**prev, "built_at": now_iso()}, False

    asset = "rena.json.gz"
    tmp = out / ".rena.json"
    download_to_file(client, url, tmp)
    try:
        index = parse_rena_json(tmp)
    finally:
        tmp.unlink(missing_ok=True)
    write_gz_json(index, out / asset)
    return {
        "built_at": now_iso(),
        "asset": asset,
        "sha256": sha256_file(out / asset),
        "size": (out / asset).stat().st_size,
        "source_url": url,
        "source_modified": modified,
        "count": len(index),
        "parser": PARSER,
    }, True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="dist", help="folder for the assets (default: dist)")
    parser.add_argument("--previous", default="", help="previous manifest.json, to reuse unchanged assets")
    parser.add_argument("--seao-months", type=int, default=SEAO_MONTHS, help="monthly SEAO files to include (default: 36)")
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    previous: dict[str, Any] = {}
    if args.previous and Path(args.previous).exists():
        try:
            previous = json.loads(Path(args.previous).read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"WARNING: could not read previous manifest: {exc}")

    timeout = httpx.Timeout(300.0, connect=30.0)
    with httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        print("RBQ...")
        rbq = build_rbq(client, out, previous)
        print(f"  rbq.zip {rbq['size'] / 1e6:.1f} MB")

        print("SEAO...")
        seao, rebuilt, parsed = build_seao(client, out, previous, args.seao_months)
        print(f"  {len(seao['months'])} months ({rebuilt} rebuilt)")
        seao["window_parser"] = WINDOW_PARSER
        seao["windows"] = build_windows(client, out, previous, seao["months"], parsed)
        print(f"  {len(seao['windows'])} pre-merged windows")

        print("RENA...")
        rena, rena_rebuilt = build_rena(client, out, previous)
        print(f"  {'rebuilt' if rena_rebuilt else 'unchanged'} ({rena.get('count', '?')} NEQs)")

    manifest = {
        "schema": SCHEMA,
        "built_at": now_iso(),
        "rbq": rbq,
        "rena": rena,
        "seao": seao,
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"Wrote {out / 'manifest.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
