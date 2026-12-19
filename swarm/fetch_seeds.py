"""Resolve DOIs to PMIDs and fetch title + abstract from NCBI E-utilities."""
import csv
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
UA = {"User-Agent": "seed-bibliography-builder/1.0"}


def get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def pmid_for_doi(doi: str) -> str:
    q = urllib.parse.quote(f'"{doi}"[AID] OR "{doi}"[DOI]')
    data = json.loads(get(f"{EUTILS}/esearch.fcgi?db=pubmed&retmode=json&term={q}"))
    ids = data.get("esearchresult", {}).get("idlist", [])
    return ids[0] if ids else ""


def fetch(pmids: list[str]) -> dict[str, dict]:
    xml = get(f"{EUTILS}/efetch.fcgi?db=pubmed&retmode=xml&id={','.join(pmids)}")
    out = {}
    for art in ET.fromstring(xml).iter("PubmedArticle"):
        pmid = art.findtext(".//PMID", "")
        title = "".join(art.find(".//ArticleTitle").itertext()).strip().rstrip(".")
        parts = []
        for ab in art.iter("AbstractText"):
            label = ab.get("Label")
            text = "".join(ab.itertext()).strip()
            parts.append(f"{label}: {text}" if label else text)
        year = art.findtext(".//PubDate/Year") or art.findtext(".//PubDate/MedlineDate", "")[:4]
        out[pmid] = {"title": re.sub(r"\s+", " ", title),
                     "abstract": re.sub(r"\s+", " ", " ".join(parts)),
                     "year": year,
                     "journal": art.findtext(".//Journal/ISOAbbreviation", "")}
    return out


def main(doi_file: str, out_file: str) -> None:
    entries = [line.split("\t") for line in
               open(doi_file, encoding="utf-8").read().splitlines() if line.strip()]
    found, missing = {}, []
    for doi, label in entries:
        pmid = pmid_for_doi(doi)
        time.sleep(0.4)
        if pmid:
            found[pmid] = (doi, label)
        else:
            missing.append((doi, label))
        print(f"{pmid or 'NOT FOUND':>10}  {doi}", file=sys.stderr)
    records = fetch(list(found))
    with open(out_file, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(["pmid", "title", "abstract", "proteins"])
        for pmid, rec in sorted(records.items(), key=lambda kv: kv[1]["year"]):
            w.writerow([pmid, rec["title"], rec["abstract"], ""])
    print(f"\n{len(records)} publications written to {out_file}", file=sys.stderr)
    for doi, label in missing:
        print(f"no PMID: {doi}  ({label})", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
