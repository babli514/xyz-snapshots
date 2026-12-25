#!/usr/bin/env python3
"""Build the public snapshot assets for the Quebec RBQ Actor (RBQ, SEAO, RENA).

The snapshot is published as GitHub Release assets by .github/workflows/refresh.yml and read
by the Actor from https://github.com/babli514/xyz-snapshots/releases/latest/download/<asset>.

Assets:
  manifest.json          schema, per-section built_at, checksums and asset names
  rbq.zip                the RBQ active-license extract (rebuilt every run)
  seao-YYYYMM.json.gz    per-month SEAO supplier aggregates (rebuilt only when a new month appears)
  rena.json.gz           RENA index (rebuilt only when the source file changes)
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
SEAO_MONTHS = 36
RECENT_AWARDS = 5
USER_AGENT = "xyz-snapshots/1.0 (Apify Actor snapshot builder)"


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
            found[match.group(2)] = {
                "month": match.group(2)[:6],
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


def build_rbq(client: httpx.Client, out: Path) -> dict[str, Any]:
    path = out / "rbq.zip"
    download_to_file(client, RBQ_CSV_ZIP_URL, path)
    return {
        "built_at": now_iso(),
        "asset": "rbq.zip",
        "sha256": sha256_file(path),
        "size": path.stat().st_size,
        "source_url": RBQ_CSV_ZIP_URL,
    }


def build_seao(
    client: httpx.Client, out: Path, previous: dict[str, Any], months: int = SEAO_MONTHS
) -> tuple[dict[str, Any], int]:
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
        rebuilt += 1
        print(f"  SEAO {month}: {len(index):,} suppliers")

    entries.sort(key=lambda m: str(m["month"]), reverse=True)
    return {
        "built_at": now_iso(),
        "period": f"{entries[-1]['start']}-{entries[0]['end']}",
        "months": entries,
    }, rebuilt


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
        rbq = build_rbq(client, out)
        print(f"  rbq.zip {rbq['size'] / 1e6:.1f} MB")

        print("SEAO...")
        seao, rebuilt = build_seao(client, out, previous, args.seao_months)
        print(f"  {len(seao['months'])} months ({rebuilt} rebuilt)")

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
