"""Spot-check VARR publications for a true VA relationship.

Selects records (random sample and/or suspect records) from docs/data/FY<nn>/publications.json,
looks each up in PubMed, OpenAlex and Crossref, and reports whether any source shows
a VA affiliation or VA funding.

Examples:
    python va_audit.py --fy 26 --random 25 --suspect 25 --seed 1
    python va_audit.py --fy 26 --suspect 50 --reasons no_facility,many_facilities
    python va_audit.py --fy 26 --ids doi:10.1016/j.psychres.2026.117172
"""
import argparse
import csv
import json
import random
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).parent
EMAIL = "va-audit@example.org"  # replace with a real contact for polite-pool API access

VA_AFFIL = re.compile(
    r"veterans?\s+(affairs|administration|health|hospital|medical|home)|"
    r"department of veterans|\bVAMC\b|\bVA\s+(medical|health|hospital|healthcare|"
    r"research|boston|palo|puget|portland|connecticut|pittsburgh|ann arbor|"
    r"[A-Z][a-z]+\s+(healthcare|health care|medical))|\bVHA\b|\bVAPHS\b|\bVISN\b|"
    r"\bVA\b.{0,40}(center|system|hospital)",
    re.I,
)
VA_FUNDER = re.compile(
    r"veterans?\s+(affairs|administration|health)|department of veterans|"
    r"\bVA\b|\bCSR&D\b|\bBLR&D\b|\bHSR&D\b|\bRR&D\b|\bQUERI\b",
    re.I,
)


# ---------- selection ----------
def load(fy):
    p = ROOT / "docs" / "data" / f"FY{fy}" / "publications.json"
    return json.loads(p.read_text(encoding="utf-8"))


def tier_of(rec):
    """A = ORD funding evidence + one facility; B = facility only; C = weakest (no facility or multi without funding)."""
    n = len(rec.get("facilities") or [])
    if rec.get("hasOrdEvidence") and n == 1:
        return "A"
    if n >= 1 and (rec.get("hasOrdEvidence") or n == 1):
        return "B"
    return "C"


def load_not_in_pubtracker(fy):
    """FY records flagged 'not in PubTracker' (90% title threshold), with best near-miss score from the gap file."""
    base = ROOT / "docs" / "data" / f"FY{fy}"
    d = json.loads((base / "not_in_pubtracker.json").read_text(encoding="utf-8"))
    gap = json.loads((base / "pubtracker_gap.json").read_text(encoding="utf-8"))
    best = {r[0]: r[-1] for r in gap["records"]}
    names = d["facilities"]
    out = []
    for r in d["records"]:
        (pid, date, period, title, journal, doi, pmid, fac, found, ord_funded,
         codes, portfolio, funders, grants, pmc, source) = r
        if found:
            continue
        rec = {
            "id": pid, "title": title, "date": date, "journal": journal, "authors": "",
            "doiLink": f"https://doi.org/{doi}" if doi else "",
            "pubmedLink": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else "",
            "facilities": [names[i] for i in fac], "hasOrdEvidence": bool(ord_funded),
            "sopEligible": True, "fundersListed": funders, "grants": grants,
            "bestScore": best.get(pid, 0),
        }
        rec["tier"] = tier_of(rec)
        out.append(rec)
    return out


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5)
    return ((c - m) / d, (c + m) / d)


def stratified_sample(pool, n, rng):
    """Proportional allocation by tier (at least 1 per non-empty tier)."""
    by = {}
    for p in pool:
        by.setdefault(p["tier"], []).append(p)
    out = []
    for t, items in sorted(by.items()):
        k = max(1, round(n * len(items) / len(pool)))
        out += [(p, f"random:tier{t}") for p in rng.sample(items, min(k, len(items)))]
    return out


def doi_of(rec):
    m = re.search(r"10\.\d{4,9}/\S+", rec.get("doiLink") or rec.get("id") or "")
    return m.group(0).lower() if m else None


def pmid_of(rec):
    m = re.search(r"/(\d+)/?$", rec.get("pubmedLink") or "")
    return m.group(1) if m else None


def suspect_reasons(rec):
    r = []
    if not rec.get("facilities"):
        r.append("no_facility")
    if len(rec.get("facilities") or []) >= 6:
        r.append("many_facilities")
    if not rec.get("hasOrdEvidence") and rec.get("facilities"):
        r.append("no_va_funding_evidence")
    if not doi_of(rec) and not pmid_of(rec):
        r.append("no_identifier")
    if rec.get("facilityMatchStatus") not in (None, "Single facility", "Multiple facilities"):
        r.append("odd_match_status")
    if len((rec.get("authors") or "").split(";")) >= 100:
        r.append("huge_author_list")
    return r


def select(pubs, n_random, n_suspect, reasons, rng):
    chosen, seen = [], set()
    pool = [p for p in pubs if p.get("sopEligible", True)]
    for p in rng.sample(pool, min(n_random, len(pool))):
        chosen.append((p, "random")); seen.add(p["id"])
    sus = []
    for p in pubs:
        rs = [x for x in suspect_reasons(p) if not reasons or x in reasons]
        if rs and p["id"] not in seen:
            sus.append((p, ",".join(rs)))
    for p, why in rng.sample(sus, min(n_suspect, len(sus))):
        chosen.append((p, "suspect:" + why))
    return chosen


# ---------- lookups ----------
def get(url, retries=3):
    req = urllib.request.Request(url, headers={"User-Agent": f"va-audit ({EMAIL})"})
    for i in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except Exception as e:
            if i == retries - 1:
                return None
            time.sleep(1.5 * (i + 1))


def check_pubmed(pmid, doi):
    if not pmid and doi:
        raw = get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?db=pubmed&retmode=json&term="
                  + urllib.parse.quote(doi + "[AID]"))
        try:
            ids = json.loads(raw)["esearchresult"]["idlist"] if raw else []
            pmid = ids[0] if ids else None
        except Exception:
            pmid = None
    if not pmid:
        return None
    raw = get(f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&retmode=xml&id={pmid}")
    if not raw:
        return None
    root = ET.fromstring(raw)
    affs = [(a.text or "") for a in root.iter("Affiliation")]
    agencies = [(a.text or "") for a in root.iter("Agency")]
    return {
        "affiliations": [a for a in affs if VA_AFFIL.search(a)][:3],
        "funders": [a for a in agencies if VA_FUNDER.search(a)][:3],
        "total_affiliations": len(affs),
    }


def check_openalex(doi):
    if not doi:
        return None
    raw = get(f"https://api.openalex.org/works/doi:{urllib.parse.quote(doi)}?mailto={EMAIL}")
    if not raw:
        return None
    w = json.loads(raw)
    affs, insts = [], []
    for a in w.get("authorships", []):
        affs += [s for s in a.get("raw_affiliation_strings", []) if VA_AFFIL.search(s)]
        insts += [i["display_name"] for i in a.get("institutions", []) if VA_AFFIL.search(i.get("display_name", ""))]
    funders = [f.get("funder_display_name") for f in (w.get("grants") or [])
               if VA_FUNDER.search(f.get("funder_display_name", "") or "")]
    return {"affiliations": sorted(set(affs))[:3], "institutions": sorted(set(insts))[:3],
            "funders": sorted(set(funders))[:3]}


def check_crossref(doi):
    if not doi:
        return None
    raw = get(f"https://api.crossref.org/works/{urllib.parse.quote(doi)}?mailto={EMAIL}")
    if not raw:
        return None
    m = json.loads(raw)["message"]
    affs = [x.get("name", "") for a in m.get("author", []) for x in a.get("affiliation", [])]
    funders = [f.get("name", "") for f in m.get("funder", [])]
    return {"affiliations": [a for a in affs if VA_AFFIL.search(a)][:3],
            "funders": [f for f in funders if VA_FUNDER.search(f)][:3]}


def verdict(res):
    looked = [k for k, v in res.items() if v is not None]
    if not looked:
        return "UNVERIFIABLE"
    aff = any(res[k] and (res[k].get("affiliations") or res[k].get("institutions")) for k in looked)
    fund = any(res[k] and res[k].get("funders") for k in looked)
    if aff:
        return "CONFIRMED_AFFILIATION"
    if fund:
        return "FUNDING_ONLY"
    return "NO_VA_FOUND"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fy", default="26")
    ap.add_argument("--random", type=int, default=0, help="number of random records")
    ap.add_argument("--suspect", type=int, default=0, help="number of suspect records")
    ap.add_argument("--reasons", default="", help="comma list limiting suspect reasons")
    ap.add_argument("--population", choices=["all", "not_in_pubtracker"], default="all",
                    help="not_in_pubtracker samples only records tagged non-compliant (stratified by evidence tier)")
    ap.add_argument("--near-miss", type=int, default=0,
                    help="(not_in_pubtracker) also check N records whose best PubTracker title score is 70-89.9")
    ap.add_argument("--ids", default="", help="comma list of record ids to check (e.g. doi:10.x/y)")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    nip = a.population == "not_in_pubtracker"
    pubs = load_not_in_pubtracker(a.fy) if nip else load(a.fy)
    rng = random.Random(a.seed)
    if a.ids:
        wanted = {i.strip() for i in a.ids.split(",")}
        chosen = [(p, "manual") for p in pubs if p["id"] in wanted]
    elif nip:
        chosen = stratified_sample(pubs, a.random, rng) if a.random else []
        seen = {p["id"] for p, _ in chosen}
        sus = [(p, "suspect:" + ",".join(x for x in suspect_reasons(p) if not a.reasons or x in a.reasons.split(",")))
               for p in pubs if p["id"] not in seen
               and [x for x in suspect_reasons(p) if not a.reasons or x in a.reasons.split(",")]]
        chosen += rng.sample(sus, min(a.suspect, len(sus)))
        seen |= {p["id"] for p, _ in chosen}
        near = [p for p in pubs if 70 <= p["bestScore"] < 90 and p["id"] not in seen]
        chosen += [(p, f"near_miss:{p['bestScore']}") for p in rng.sample(near, min(a.near_miss, len(near)))]
        print(f"Population: {len(pubs):,} not-in-PubTracker records; "
              f"{sum(1 for p in pubs if 70 <= p['bestScore'] < 90):,} are near-misses (best title score 70-89.9)")
        for t in "ABC":
            print(f"  Tier {t}: {sum(1 for p in pubs if p['tier'] == t):,}")
    else:
        chosen = select(pubs, a.random, a.suspect, set(filter(None, a.reasons.split(","))), rng)
    if not chosen:
        sys.exit("No records selected.")

    out = Path(a.out or ROOT / "audit_output" / f"va_audit_FY{a.fy}_{time.strftime('%Y%m%d_%H%M%S')}.csv")
    out.parent.mkdir(exist_ok=True)
    cols = ["id", "selection", "title", "date", "journal", "facilities", "verdict",
            "pubmed", "openalex", "crossref", "evidence", "pubmedLink", "doiLink",
            "tier", "bestPubTrackerScore", "manual_pubtracker_found", "reviewer_notes"]
    counts = {}
    tier_counts = {}
    with out.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, cols)
        w.writeheader()
        for i, (p, why) in enumerate(chosen, 1):
            doi, pmid = doi_of(p), pmid_of(p)
            res = {"pubmed": check_pubmed(pmid, doi), "openalex": check_openalex(doi),
                   "crossref": check_crossref(doi)}
            v = verdict(res)
            counts[v] = counts.get(v, 0) + 1
            ev = " | ".join(
                f"{k}: {(r.get('affiliations') or r.get('institutions') or r.get('funders') or [''])[0][:120]}"
                for k, r in res.items() if r and (r.get("affiliations") or r.get("institutions") or r.get("funders")))
            w.writerow({"id": p["id"], "selection": why, "title": p["title"], "date": p["date"],
                        "journal": p["journal"], "facilities": "; ".join(p.get("facilities") or []),
                        "verdict": v, **{k: ("not found" if r is None else "found") for k, r in res.items()},
                        "evidence": ev, "pubmedLink": p.get("pubmedLink"), "doiLink": p.get("doiLink"),
                        "tier": p.get("tier", ""), "bestPubTrackerScore": p.get("bestScore", "")})
            tier_counts.setdefault(p.get("tier", "-"), {}).setdefault(v, 0)
            tier_counts[p.get("tier", "-")][v] += 1
            f.flush()
            print(f"[{i}/{len(chosen)}] {v:22} {why[:30]:30} {p['title'][:60]}")
            time.sleep(0.4)
    print("\nSummary:", counts)
    if nip:
        print("\nShare with a VA affiliation confirmed (95% Wilson CI), by tier:")
        for t, c in sorted(tier_counts.items()):
            n = sum(c.values())
            lo, hi = wilson(c.get("CONFIRMED_AFFILIATION", 0), n)
            print(f"  Tier {t}: {c.get('CONFIRMED_AFFILIATION', 0)}/{n} = "
                  f"{c.get('CONFIRMED_AFFILIATION', 0) / n:.0%} [{lo:.0%}-{hi:.0%}]")
        print("Fill 'manual_pubtracker_found' in the CSV after searching PubTracker to measure matcher misses.")
    print("Report:", out)


if __name__ == "__main__":
    main()
