"""Smoke test: exercise the app's main pages against the real Elasticsearch index.

Usage (from the repo root):  venv/bin/python scripts/smoke_test.py
Talks to Elasticsearch through the public proxy so it works off-campus; override with ES_HOST.
Exits 1 if any check fails. Run it before pushing to main, since a push deploys the public site.
"""
import csv
import io
import os
import re
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("ES_HOST", "https://sandbox2.htrc.illinois.edu/es")
os.chdir(REPO)
sys.path.insert(0, REPO)

import app as app_module  # noqa: E402

BIG_CLUSTER = "244994"                  # largest cluster (4,503); includes proprietary (aps) witnesses
OPEN_DOC = "-6615218339428861290:832"   # open trove witness (plain-text document view)
MB = 1_000_000

client = app_module.app.test_client()
es = app_module.es
failures = []


def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""))
    if not ok:
        failures.append(name)


def skip(name, why):
    print(f"SKIP  {name}  ({why})")


def get(url, **kwargs):
    resp = client.get(url, **kwargs)
    return resp, resp.get_data()


def first_doc(*filters, source=("p1seq",)):
    r = es.search(body={
        "query": {"bool": {"filter": list(filters)}},
        "_source": list(source),
        "size": 1,
    })
    hit = r["hits"]["hits"][0]
    return hit["_id"], hit["_source"]


def main():
    # ---- Static pages, health, robots ----------------------------------------
    resp, body = get("/")
    check("landing page", resp.status_code == 200 and b'name="query"' in body, f"status {resp.status_code}")
    check("mobile menu uses Bootstrap 5 attributes", b'data-bs-toggle="collapse"' in body)
    check("Bootstrap 4 CSS is gone", b"bootstrap/4.4.1" not in body)

    resp, body = get("/about")
    check("about page", resp.status_code == 200, f"status {resp.status_code}")

    resp, body = get("/health")
    check("health endpoint", resp.status_code == 200, f"status {resp.status_code}")

    resp, body = get("/robots.txt")
    check("robots.txt blocks search results",
          resp.status_code == 200 and b"Disallow: /?" in body and b"loc-proxy" not in body,
          f"status {resp.status_code}")

    resp, body = get("/loc-proxy?url=https://www.loc.gov/")
    check("old /loc-proxy route is gone", resp.status_code == 404, f"status {resp.status_code}")

    # ---- Search ---------------------------------------------------------------
    resp, body = get("/?query=raven")
    check("search page renders", resp.status_code == 200 and b"Reprints matching search query" in body,
          f"status {resp.status_code}")
    check("search page under 0.5 MB", len(body) < MB / 2, f"{len(body) / MB:.2f} MB")
    check("search page doesn't load Mirador", b"mirador.min.js" not in body)
    check("search page has no hidden cluster dump", b"'doc_count'" not in body)

    resp, body = get("/?query=raven&from_=20&sort_by=min_year")
    check("page 2 has a real Previous link",
          b"Previous page" in body and b'history.back(1)" class="btn btn-primary"' not in body)
    sort_inputs = body.count(b'name="sort_by" value="min_year"')
    check("sort survives pagination", sort_inputs >= 3, f"{sort_inputs} sort inputs")

    resp, body = get("/?query=zzqxjvwkplm")
    check("zero-hit search shows empty state",
          resp.status_code == 200 and b"No results found" in body and b"Showing clusters" not in body,
          f"status {resp.status_code}")

    resp, body = get("/?query=")
    check("empty query asks for a word instead of searching everything",
          resp.status_code == 200 and b"Type a word or phrase" in body and b"Showing clusters" not in body,
          f"status {resp.status_code}")

    resp, body = get("/?query=%22unbalanced+raven")
    check("malformed query falls back to a word search with a note",
          resp.status_code == 200 and b'class="alert alert-info' in body and b"Reprints matching search query" in body,
          f"status {resp.status_code}")

    for q in ["*ing", "/ra.en/", "said:raven", "ra*"]:
        resp, body = get("/", query_string={"query": q})
        check(f"query {q!r} is handled (not a 500)", resp.status_code in (200, 400), f"status {resp.status_code}")

    # ---- Phase 3: honest totals, filters, chips, sorting --------------------------
    resp, body = get("/?query=temperance+pledge")
    m = re.search(rb"\(([\d,]+) total reprints", body)
    total_shown = int(m.group(1).replace(b",", b"")) if m else 0
    check("search totals aren't capped at 10,000", total_shown > 10000, f"{total_shown:,} shown")
    check("search page has search tips", b"Search tips" in body)

    for q, chip in [("year:1840-1860 raven", "Years: 1840–1860"),
                    ("collection:trove raven", "Collection: Trove (Australia)"),
                    ("collection:ca raven", "Collection: Chronicling America")]:
        resp, body = get("/", query_string={"query": q})
        check(f"filter {q.split()[0]!r} applies and shows a removable chip",
              resp.status_code == 200 and f">{chip} <span".encode() in body and b"Showing clusters" in body,
              f"status {resp.status_code}")

    resp, body = get("/?query=raven")
    check("broad search explains the 10,000-cluster limit", b"matches about" in body)
    hidden = [name for name in (b"Gale 19th-Century", b"Gale British Library", b"ProQuest American",
                                b"Times Digital Archive") if name in body]
    check("collection filter hides proprietary collections",
          b"Chronicling America (" in body and not hidden, f"shown: {hidden}")
    check("Chronicling America codes are one collection filter",
          body.count(b"Chronicling America (") == 1 and b"(acdc)" not in body and b"(ca-new)" not in body)
    check("no Access filter", b'id="heading-Access"' not in body)
    resp, body = get("/?query=raven&sort_by=best")
    check("best-match sort works", resp.status_code == 200 and b"Showing clusters" in body,
          f"status {resp.status_code}")

    resp, body = get("/about")
    check("about page documents the search syntax", b'id="search-syntax"' in body)

    # ---- Highlighting / escaping ----------------------------------------------
    hl = str(app_module.highlight_filter("<script>alert(1)</script> The Raven's wing", "raven"))
    check("highlight escapes OCR markup", "&lt;script&gt;" in hl and "<script>" not in hl, hl[:80])
    check("highlight is case-insensitive", "<b>Raven</b>" in hl, hl[-40:])
    hl = str(app_module.highlight_filter("a temperance\n pledge was signed", 'year:1850 "temperance pledge"'))
    check("highlight matches phrases and ignores filters", "<b>temperance\n pledge</b>" in hl, hl)

    # ---- Cluster pages ----------------------------------------------------------
    _, total = es.retrieve_cluster(BIG_CLUSTER, 0, 0)
    pages = -(-total // app_module.CLUSTER_PAGE_SIZE)

    resp, body = get(f"/cluster/{BIG_CLUSTER}")
    check("largest cluster renders", resp.status_code == 200, f"status {resp.status_code}")
    check("largest cluster page under 2 MB", len(body) < 2 * MB, f"{len(body) / MB:.2f} MB")
    check("largest cluster shows its full size and a Next link",
          f"Cluster size: {total}".encode() in body and "Next →".encode() in body, f"total {total}")

    resp, body = get(f"/cluster/{BIG_CLUSTER}?page={pages}")
    check("last cluster page renders", resp.status_code == 200 and "Next →".encode() not in body,
          f"page {pages}, status {resp.status_code}")
    resp, body = get(f"/cluster/{BIG_CLUSTER}?page=999")
    check("cluster page past the end is a 404", resp.status_code == 404, f"status {resp.status_code}")

    resp, body = get("/cluster/999999999999")
    check("missing cluster is a 404", resp.status_code == 404, f"status {resp.status_code}")

    resp, body = get(f"/cluster/{BIG_CLUSTER}?download_csv=1")
    rows = list(csv.DictReader(io.StringIO(body.decode("utf-8"))))
    check("CSV has every witness", len(rows) == total, f"{len(rows)} of {total} rows")
    check("CSV has no duplicate witnesses", len({r["Witness_id"] for r in rows}) == len(rows))
    closed = [r for r in rows if r["Open"].lower() == "false"]
    opened = [r for r in rows if r["Open"].lower() == "true"]
    check("CSV has proprietary rows to test", len(closed) > 0, f"{len(closed)} rows")
    leaked = [r for r in closed if r["URL"] or r["Images"] or r["Paragraphs"]]
    check("CSV hides text, URLs and images for proprietary rows", not leaked, f"{len(leaked)} leaking rows")
    check("CSV keeps text for open rows", any(r["Paragraphs"] for r in opened))

    if len(rows) > 2100:
        target = rows[2100]["Witness_id"]
        resp, body = get(f"/cluster/{BIG_CLUSTER}?focus={target}")
        check("focus link opens the page holding that witness",
              resp.status_code == 200 and f'id="w-{target}"'.encode() in body and b"witness-focus" in body,
              f"status {resp.status_code}")

    # ---- Documents ---------------------------------------------------------------
    resp, body = get(f"/document/{OPEN_DOC}")
    check("open document renders", resp.status_code == 200, f"status {resp.status_code}")

    resp, body = get("/document/does-not-exist")
    check("missing document is a 404", resp.status_code == 404, f"status {resp.status_code}")

    aps_id, _ = first_doc({"term": {"corpus.keyword": "aps"}}, {"exists": {"field": "url"}})
    resp, body = get(f"/document/{aps_id}")
    check("proprietary document page hides its ProQuest URL",
          resp.status_code == 200 and b"proquest.com" not in body, f"status {resp.status_code}")

    ca_id, ca_src = first_doc({"term": {"cluster": int(BIG_CLUSTER)}}, {"term": {"corpus.keyword": "ca"}})
    ca_seq = ca_src.get("p1seq")
    resp, body = get(f"/document/{ca_id}")
    check("CA document page loads Mirador", resp.status_code == 200 and b"mirador.min.js" in body,
          f"status {resp.status_code}")
    check("CA document page has the reprint panel", b'id="reprint-gallery"' in body)
    manifest = re.search(rb'const locManifestUrl = "([^"]+)"', body)

    # ---- Viewer endpoints --------------------------------------------------------
    resp, body = get(f"/page-reprints/{ca_id}.json?seq={ca_seq}")
    data = resp.get_json(silent=True) or {}
    reprints = data.get("reprints", [])
    check("page-reprints responds", resp.status_code == 200, f"status {resp.status_code}")
    check("page-reprints has no _debug payload", "_debug" not in data)
    exposed = [r for r in reprints if r.get("open") != "true" and r.get("snippet")]
    check("page-reprints sends no proprietary snippets", not exposed, f"{len(exposed)} exposed")
    if reprints:
        counts = es.get_cluster_counts(r["cluster_id"] for r in reprints)
        check("page-reprints cluster counts are exact",
              all(counts.get(r["cluster_id"]) == r["cluster_count"] for r in reprints))

    resp, body = get(f"/annotations/{ca_id}.json?canvasId=test&seq={ca_seq}&canvas_w=1000&canvas_h=1500")
    check("annotations respond", resp.status_code == 200, f"status {resp.status_code}")
    ids = [a.get("id", "") for a in (resp.get_json(silent=True) or {}).get("items", [])]
    check("annotation ids name their cluster", ids and all("#anno-c" in i or "#anno-pct" in i for i in ids),
          f"{len(ids)} boxes")

    # Manifests come from our index (LOC's item API rate-limits the server).
    resp, body = get("/ca-manifest/sn89055016/1863-10-20/1.json")
    pages = [c.get("vt_seq") for c in (resp.get_json(silent=True) or {}).get("items", [])]
    check("CA manifest is built from the index", resp.status_code == 200 and pages == [1, 2, 3, 4],
          f"status {resp.status_code}, pages {pages}")

    def first_image_service(r):
        items = (r.get_json(silent=True) or {}).get("items") or [{}]
        return items[0].get("items", [{}])[0].get("items", [{}])[0].get("body", {}).get("service", [{}])[0].get("id", "")
    check("default manifest serves images through our proxy",
          "/loc-image/service:" in first_image_service(resp))
    resp, body = get("/ca-manifest/sn89055016/1863-10-20/1.json?images=direct")
    check("?images=direct manifest points browsers straight at LOC",
          first_image_service(resp).startswith("https://tile.loc.gov/image-services/iiif/service:"))

    resp, body = get("/loc-image/service:ndnp:idhi:batch_idhi_bronte_ver01:data:sn89055016:00295869446:1863102001:0025/info.json")
    if resp.status_code == 503:
        skip("viewer asks LOC for 1024px tiles", "LOC is rate-limiting this machine")
    else:
        tiles = (resp.get_json(silent=True) or {}).get("tiles") or [{}]
        check("viewer asks LOC for 1024px tiles", resp.status_code == 200 and tiles[0].get("width", 0) >= 1024,
              f"status {resp.status_code}, tiles {tiles}")

    resp, body = get(f"/cluster-preview/{BIG_CLUSTER}.json?exclude={ca_id}")
    preview = resp.get_json(silent=True) or {}
    samples = preview.get("samples", [])
    check("reprint panel data",
          resp.status_code == 200 and preview.get("witnesses") == total and 0 < len(samples) <= 4
          and all(x["thumb"].startswith("https://tile.loc.gov/image-services/iiif/service:") for x in samples)
          and all(x["thumb_proxy"].startswith("/loc-image/service:") for x in samples)
          and all(ca_id not in x["doc_url"] for x in samples),
          f"status {resp.status_code}, {len(samples)} samples")

    resp, body = get(f"/annotations/{ca_id}.json?canvasId=test&seq={ca_seq}&canvas_w=abc&canvas_h=1500")
    check("bad canvas size is not a 500", resp.status_code != 500, f"status {resp.status_code}")

    ia_id, ia_src = first_doc({"term": {"corpus.keyword": "ia"}})
    t = time.time()
    resp, body = get(f"/page-reprints/{ia_id}.json?seq={ia_src.get('p1seq') or 0}")
    elapsed = time.time() - t
    check("IA page-reprints answers in under 15 s", resp.status_code == 200 and elapsed < 15,
          f"status {resp.status_code}, {elapsed:.1f} s")

    # ---- Manifest cache can't be poisoned by the Host header ---------------------
    if manifest:
        url = manifest.group(1).decode()
        spoofed = client.get(url, base_url="https://evil.example")
        normal = client.get(url)
        if spoofed.status_code == 502 or normal.status_code == 502:
            skip("manifest ignores a spoofed Host", "LOC unreachable")
        else:
            check("manifest ignores a spoofed Host",
                  normal.status_code == 200 and b"evil.example" not in normal.get_data(),
                  f"status {normal.status_code}")
    else:
        skip("manifest ignores a spoofed Host", "no CA manifest URL on the document page")

    print(f"\n{len(failures)} failed" if failures else "\nall checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
