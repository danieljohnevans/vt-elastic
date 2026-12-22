import re, requests, urllib.parse
from flask import Flask, render_template, request, Response, url_for, jsonify, make_response, abort, stream_with_context, send_from_directory
from elasticsearch import ApiError, BadRequestError, ConnectionTimeout, NotFoundError, TransportError
from markupsafe import Markup, escape

from search import Search, MAX_RESULT_WINDOW
import csv
import io
import os
import hashlib
import pathlib
import tempfile
import threading
import time
from functools import lru_cache
import json


app = Flask(__name__)
es = Search()


@app.errorhandler(404)
def page_not_found(e):
    return render_template('error.html', heading="Page not found",
                           message="We couldn't find that page, document or cluster."), 404


@app.errorhandler(ConnectionTimeout)
def search_timed_out(e):
    app.logger.warning("Elasticsearch request timed out: %s", request.full_path)
    return render_template('error.html', heading="That search took too long",
                           message="Try a more specific search. Searches you have already run come back much faster."), 504


@app.errorhandler(TransportError)
def search_unavailable(e):
    app.logger.exception("Elasticsearch unreachable")
    return render_template('error.html', heading="Search is temporarily unavailable",
                           message="The search index can't be reached right now. Please try again in a few minutes."), 503


@app.errorhandler(ApiError)
def search_api_error(e):
    # The /es nginx proxy answers 504 itself when a query runs past its 60 s timeout.
    status = getattr(getattr(e, "meta", None), "status", None)
    if status == 504:
        return search_timed_out(e)
    if status in (502, 503):
        return search_unavailable(e)
    app.logger.exception("Elasticsearch error")
    return server_error(e)


@app.errorhandler(500)
def server_error(e):
    return render_template('error.html', heading="Something went wrong",
                           message="An unexpected error occurred. Please try again."), 500


def _get_document_or_404(doc_id):
    try:
        return es.retrieve_document(doc_id)
    except NotFoundError:
        abort(404)


@app.get("/health")
def health():
    if es.ping():
        return Response("ok\n", mimetype="text/plain", headers={"Cache-Control": "no-store"})
    return Response("elasticsearch unreachable\n", status=503, mimetype="text/plain",
                    headers={"Cache-Control": "no-store"})


@app.get("/robots.txt")
def robots_txt():
    # The rules live in robots.txt at the repo root. On Reclaim, Apache serves that same
    # file directly (an `Alias /robots.txt` in /etc/httpd/conf.d/wsgi.conf), so keep the
    # file, not this route, as the single source.
    return send_from_directory(app.root_path, "robots.txt", mimetype="text/plain")


# ---- Highlighting search terms in OCR text (cluster and document pages) -------

_HL_OPERATORS = {"AND", "OR", "NOT"}


@lru_cache(maxsize=256)
def _highlight_regex(search_term: str):
    """Case-insensitive regex for the words and quoted phrases of a search, or None."""
    _, text_query = extract_filters(search_term or '')
    patterns = []
    for phrase in re.findall(r'"([^"]+)"', text_query):
        words = re.findall(r"[\w']+", phrase)
        if words:
            patterns.append(r'\s+'.join(re.escape(w) for w in words))
    for token in re.findall(r"[\w'*?]+", re.sub(r'"[^"]*"?', ' ', text_query)):
        if token in _HL_OPERATORS:
            continue
        stem = re.split(r'[*?]', token, 1)[0].strip("'")
        if len(stem) < 2:
            continue
        patterns.append(re.escape(stem) + (r'\w*' if stem != token.strip("'") else ''))
    if not patterns:
        return None
    patterns.sort(key=len, reverse=True)
    return re.compile(r'(?<!\w)(?:' + '|'.join(patterns) + r')(?!\w)', re.IGNORECASE)


@app.template_filter('highlight')
def highlight_filter(text, search_term):
    """Escape OCR text and wrap the search's words in <b>; safe to render as HTML."""
    text = text or ''
    regex = _highlight_regex(search_term or '') if search_term else None
    if regex is None:
        return escape(text)
    out, last = [], 0
    for m in regex.finditer(text):
        out.append(escape(text[last:m.start()]))
        out.append(Markup('<b>%s</b>') % m.group(0))
        last = m.end()
    out.append(escape(text[last:]))
    return Markup('').join(out)


# ---- Turning the user's query into an Elasticsearch clause ---------------------

_FIELD_PREFIX_RE = re.compile(r'(?<![\\\w.])([A-Za-z_][\w.]*):')
_WILDCARD_RE = re.compile(r'(?<!\\)[*?]')
SYNTAX_FALLBACK_NOTE = ("Part of your search couldn't be read as advanced syntax (for example an "
                        "unclosed quote or bracket), so we searched for the words instead.")
SHORT_WILDCARD_NOTE = "Wildcards need at least three letters before * or ?, so we searched without them."


def _sanitize_query_string(query: str):
    """
    Make a user query safe for query_string: no regex (/.../), no queries on fields other
    than `text`, and no wildcard with fewer than 3 letters before it (those expand to
    huge numbers of terms on a 330M-document index). Quoted phrases are left alone.
    Returns (query, notes).
    """
    notes = []

    def fix_token(m):
        token = m.group(0)
        w = _WILDCARD_RE.search(token)
        if not w or len(re.sub(r'\W', '', token[:w.start()])) >= 3:
            return token
        if '*' in token and SHORT_WILDCARD_NOTE not in notes:
            notes.append(SHORT_WILDCARD_NOTE)
        return _WILDCARD_RE.sub('', token)

    parts = re.split(r'("[^"]*")', query)
    for i in range(0, len(parts), 2):          # even indexes are outside quotes
        seg = parts[i].replace('/', r'\/')
        seg = _FIELD_PREFIX_RE.sub(lambda m: m.group(0) if m.group(1) == 'text' else m.group(1) + r'\:', seg)
        parts[i] = re.sub(r'\S+', fix_token, seg)
    return ''.join(parts).strip(), notes


def _query_string_clause(query: str) -> dict:
    return {"query_string": {
        "query": query,
        "default_field": "text",
        "default_operator": "AND",
        "analyze_wildcard": True,
        "allow_leading_wildcard": False,
        "lenient": True,
    }}


def _simple_query_clause(query: str) -> dict:
    """Fallback that never raises a syntax error: quoted phrases, +/-/|, prefix* only."""
    return {"simple_query_string": {
        "query": query,
        "fields": ["text"],
        "default_operator": "and",
        "lenient": True,
    }}


# Only the parts of the Phase-1 response the page uses (keeps the 10k-bucket response small).
_PHASE1_FILTER_PATH = [
    "hits.total",
    "aggregations.category-agg.buckets.key",
    "aggregations.category-agg.buckets.doc_count",
    "aggregations.year-agg.buckets.key_as_string",
    "aggregations.year-agg.buckets.doc_count",
    "aggregations.cluster-count.buckets.key",
    "aggregations.cluster-count.buckets.doc_count",
    "aggregations.cluster-count.buckets.total_size.value",
    "aggregations.cluster-count.buckets.min_date.value_as_string",
    "aggregations.cluster-count.buckets.max_date.value_as_string",
]


def _agg_buckets(results, name):
    return (results.get('aggregations') or {}).get(name, {}).get('buckets', [])


PAGE_SIZE = 20
MAX_CLUSTERS = 10000


@app.route('/', methods=['GET', 'POST'])
def handle_search():
    if request.method == 'GET' and 'query' not in request.args:
        return render_template('index.html', query='', raw_args={})

    data = request.args if request.method == 'GET' else request.form

    query   = _normalize_quotes(data.get('query', ''))
    from_   = max(data.get('from_', type=int) or 0, 0)
    sort_by = data.get('sort_by', 'count')

    filters, parsed_query = extract_filters(query)
    safe_query, notes = _sanitize_query_string(parsed_query)

    if not safe_query and not filters:
        # An empty or bare-wildcard query would aggregate over every witness in the index.
        return render_template('index.html', query=query, sort_by=sort_by, from_=0,
                               error=" ".join(["Type a word or phrase to search for."] + notes))

    filter_clauses = []
    if 'location' in filters:
        filter_clauses.append({"term": {"topdiv.keyword": filters['location']}})
    if 'cluster' in filters:
        filter_clauses.append({"term": {"cluster": filters['cluster']}})
    if 'id' in filters:
        filter_clauses.append({"term": {"id.keyword": filters['id']}})
    if 'year' in filters:
        year = filters['year']
        filter_clauses.append({"range": {"date": {"gte": f"{year}-01-01", "lte": f"{year}-12-31"}}})

    # ---- Phase 1: cheap aggregations -------------------------------------
    # Facets + the FULL list of matching clusters (key, matching count, total
    # cluster size, date range) with NO per-cluster highlighting. This lets us
    # sort and paginate across every matching cluster, not just the top N.
    # The request body is identical across pages and sorts, so Elasticsearch's
    # shard request cache answers repeats (page 2, re-sorts) in well under a second.
    phase1_aggs = {
        'category-agg': {'terms': {'field': 'topdiv.keyword'}},
        'year-agg': {'date_histogram': {'field': 'date', 'calendar_interval': 'year', 'format': 'yyyy'}},
        'cluster-count': {
            'terms': {'field': 'cluster', 'order': {'_count': 'desc'}, 'size': MAX_CLUSTERS},
            'aggs': {
                'total_size': {'max': {'field': 'size'}},
                'min_date': {'min': {'field': 'date'}},
                'max_date': {'max': {'field': 'date'}},
            },
        },
    }

    def run_phase1(clause):
        return es.search(body={"query": {"bool": {"must": [clause], "filter": filter_clauses}},
                               "aggs": phase1_aggs, "size": 0},
                         filter_path=_PHASE1_FILTER_PATH)

    text_clause = _query_string_clause(safe_query) if safe_query else {"match_all": {}}
    try:
        results = run_phase1(text_clause)
    except BadRequestError:
        # query_string rejected the syntax (unclosed quote, stray bracket, trailing AND...):
        # search the words with simple_query_string, which never raises, and say so.
        if not safe_query:
            raise
        text_clause = _simple_query_clause(safe_query)
        try:
            results = run_phase1(text_clause)
        except BadRequestError:
            return render_template('index.html', query=query, sort_by=sort_by, from_=0,
                                   error="That search couldn't be run. Check for an unclosed quote or "
                                         "bracket, or a trailing AND/OR, and try again."), 400
        notes.insert(0, SYNTAX_FALLBACK_NOTE)

    aggs = {
        'Location': {
            b['key']: b['doc_count']
            for b in sorted(_agg_buckets(results, 'category-agg'), key=lambda b: b['key'])
        },
        'Year': {
            b['key_as_string']: b['doc_count']
            for b in _agg_buckets(results, 'year-agg') if b['doc_count'] > 0
        },
    }

    # One compact row per matching cluster:
    # (cluster id, matching reprints, total reprints in cluster, min date, max date)
    clusters = []
    for b in _agg_buckets(results, 'cluster-count'):
        min_raw = (b.get('min_date') or {}).get('value_as_string')
        max_raw = (b.get('max_date') or {}).get('value_as_string')
        clusters.append((b['key'], b['doc_count'], int((b.get('total_size') or {}).get('value') or 0),
                         min_raw[:10] if min_raw else None, max_raw[:10] if max_raw else None))

    # ---- Order the full cluster list, then paginate ----------------------
    def _year(value):
        return int(value[:4]) if value else float('inf')

    sort_keys = {
        "min_year":     (lambda c: _year(c[3]), False),
        "max_year":     (lambda c: _year(c[4]), False),
        "asc_count":    (lambda c: c[1], False),
        "desc_cluster": (lambda c: c[2], True),
        "asc_cluster":  (lambda c: c[2], False),
    }
    sort_key, reverse = sort_keys.get(sort_by, (lambda c: c[1], True))  # "count" / "desc_count"
    clusters.sort(key=sort_key, reverse=reverse)

    page_items = clusters[from_:from_ + PAGE_SIZE]
    page_keys = [c[0] for c in page_items]

    # ---- Phase 2: highlighted representative hit for THIS page only -------
    # Constant cost regardless of how deep the user paginates.
    rep_by_cluster = {}
    if page_keys:
        rep_resp = es.search(body={
            "query": {"bool": {
                "must": [text_clause],
                "filter": filter_clauses + [{"terms": {"cluster": page_keys}}],
            }},
            "size": 0,
            "aggs": {
                "by_cluster": {
                    "terms": {"field": "cluster", "size": len(page_keys)},
                    "aggs": {
                        "rep_doc": {
                            "top_hits": {
                                "size": 1,
                                # Prefer an open witness, so the page only says "proprietary"
                                # when no open witness matches.
                                "sort": [{"open.keyword": {"order": "desc"}}, {"_score": {"order": "desc"}}],
                                "_source": ["cluster", "source", "date", "open", "size", "city", "dateRange"],
                                "highlight": {
                                    # Escape the OCR text; only our <b> tags are markup.
                                    "encoder": "html",
                                    "fields": {
                                        "text": {
                                            "pre_tags": ["<b>"], "post_tags": ["</b>"],
                                            "fragment_size": 250
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        })
        for bucket in rep_resp['aggregations']['by_cluster']['buckets']:
            hits = bucket.get('rep_doc', {}).get('hits', {}).get('hits', [])
            if hits:
                rep_by_cluster[bucket['key']] = hits[0]

    # Whole-cluster date range (ignores the text query) for display, page only.
    cluster_date_info = {}
    if page_keys:
        date_resp = es.search(body={
            "size": 0,
            "query": {"terms": {"cluster": page_keys}},
            "aggs": {
                "by_cluster": {
                    "terms": {"field": "cluster", "size": len(page_keys)},
                    "aggs": {
                        "min_date": {"min": {"field": "date"}},
                        "max_date": {"max": {"field": "date"}},
                    }
                }
            }
        })
        for bucket in date_resp.get("aggregations", {}).get("by_cluster", {}).get("buckets", []):
            min_raw = bucket["min_date"].get("value_as_string")
            max_raw = bucket["max_date"].get("value_as_string")
            cluster_date_info[bucket["key"]] = {
                "min_date": min_raw[:10] if min_raw else None,
                "max_date": max_raw[:10] if max_raw else None,
            }

    # ---- Build the ordered results dict for this page --------------------
    clusters_results = {}
    for cid, matching, total_size, min_date, max_date in page_items:
        hit = rep_by_cluster.get(cid, {})
        src = hit.get('_source', {})
        dates = cluster_date_info.get(cid, {"min_date": min_date, "max_date": max_date})
        clusters_results[cid] = [{
            'source': src.get('source'),
            'highlight': hit.get('highlight', {}),
            'date': src.get('date'),
            'count': matching,
            'open': src.get('open'),
            'doc_count': src.get('size', total_size),
            'city': src.get('city'),
            'min_date': dates['min_date'],
            'max_date': dates['max_date'],
        }]

    return render_template('index.html',
                           query=query,
                           sort_by=sort_by,
                           from_=from_,
                           total=((results.get('hits') or {}).get('total') or {}).get('value', 0),
                           aggs=aggs,
                           clusters_results=clusters_results,
                           cluster_total=len(clusters),
                           notice=" ".join(notes) or None)


@app.get('/document/<id>')
def get_document(id):
    src = _get_document_or_404(id).get('_source', {})
    search_term = request.args.get('search_term', '')
    corpus = src.get('corpus') or ''
    is_open = src.get('open') == 'true'

    loc_manifest_url = None
    if corpus.startswith(('ca', 'acdc')):
        try:
            # LOC's own manifest.json is Cloudflare-blocked; serve our own,
            # built from the still-reachable ?fo=json item API.
            loc_manifest_url = url_for(
                'ca_manifest',
                lccn=_lccn_from_series(src.get('series')),
                date=src.get('date'),   # e.g. "1842-01-06"
                ed=src.get('ed'),       # e.g. "1"
            )
        except Exception:
            loc_manifest_url = None

    return render_template('document.html',
                           title=src.get('source'),
                           # Proprietary witnesses: never send their text, source URL
                           # (e.g. ProQuest) or page image to the browser.
                           paragraphs=(src.get('text') or '').split('\n') if is_open else [],
                           images=src.get('page_image') if is_open else None,
                           url=src.get('url') if is_open else None,
                           place=src.get('placeOfPublication'),
                           coverage=src.get('coverage'),
                           date=src.get('date'),
                           open=src.get('open'),
                           search_term=search_term,
                           corpus=corpus,
                           manifest_id=src.get('id'),
                           canvas_index=src.get('p1seq'),
                           series=src.get('series'),
                           ed=src.get('ed'),
                           pp=src.get('pp'),
                           doc_id=id,
                           loc_manifest_url=loc_manifest_url)


CLUSTER_PAGE_SIZE = 500
CSV_HEADER = ['Title', 'Paragraphs', 'Place', 'Date', 'Open', 'URL', 'Coverage', 'Images',
              'Witness_id', 'Cluster_id']


def _cluster_csv(cluster_id):
    """
    Stream a whole cluster as CSV, CLUSTER_PAGE_SIZE witnesses at a time, so the
    largest clusters never sit in memory at once. Proprietary rows keep their metadata
    but never their text, source URL or page image.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_HEADER)
    yield buf.getvalue()
    for docs in es.iter_cluster(cluster_id, CLUSTER_PAGE_SIZE):
        buf.seek(0)
        buf.truncate(0)
        for d in docs:
            o = d.get('open', '')
            is_open = (o or '').lower() == 'true'
            writer.writerow([
                d.get('source', ''),
                (d.get('text') or '') if is_open else '',
                d.get('placeOfPublication', ''),
                d.get('date', ''),
                o,
                d.get('url', '') if is_open else '',
                d.get('coverage', ''),
                d.get('page_image', '') if is_open else '',
                d.get('_es_id', ''),
                d.get('cluster', ''),
            ])
        yield buf.getvalue()


@app.get('/cluster/<path:cluster_id>')
def get_cluster(cluster_id):
    search_term = _normalize_quotes(request.args.get('search_term', ''))

    if not cluster_id.isdigit():
        lookup = es.search(body={
            "query": {"term": {"id.keyword": cluster_id}},
            "_source": ["cluster"],
            "size": 1,
        })
        lookup_hits = lookup.get("hits", {}).get("hits", [])
        if not lookup_hits:
            abort(404)
        resolved = lookup_hits[0]["_source"].get("cluster")
        if resolved is None:
            abort(404)
        cluster_id = str(resolved)

    if request.args.get('download_csv'):
        _, total = es.retrieve_cluster(cluster_id, 0, 0)
        if not total:
            abort(404)
        return Response(
            stream_with_context(_cluster_csv(cluster_id)),
            content_type='text/csv',
            headers={'Content-Disposition': f'attachment; filename=cluster_{cluster_id}_data.csv'},
        )

    # Big clusters are paginated. A ?focus=<witness id> link (from the viewer's
    # annotations) opens the page that holds that witness and scrolls to it.
    focus = request.args.get('focus') or None
    page = request.args.get('page', type=int)
    if page is None and focus:
        position = es.cluster_position(cluster_id, focus)
        page = position // CLUSTER_PAGE_SIZE + 1 if position is not None else 1
    page = max(page or 1, 1)
    first = (page - 1) * CLUSTER_PAGE_SIZE
    if first >= MAX_RESULT_WINDOW:
        abort(404)

    cluster, total = es.retrieve_cluster(cluster_id, first, CLUSTER_PAGE_SIZE)
    if not cluster:
        abort(404)
    page_count = min(-(-total // CLUSTER_PAGE_SIZE), MAX_RESULT_WINDOW // CLUSTER_PAGE_SIZE)

    def is_open(d):
        return (d.get('open') or '').lower() == 'true'

    return render_template(
        'cluster.html',
        titles=[d.get('source', '') for d in cluster],
        paragraphs=[(d.get('text') or '').split('\n') if is_open(d) else [] for d in cluster],
        place=[d.get('placeOfPublication', '') for d in cluster],
        date=[d.get('date', '') for d in cluster],
        open=[d.get('open', '') for d in cluster],
        url=[d.get('url', '') if is_open(d) else '' for d in cluster],
        coverage=[d.get('coverage', '') for d in cluster],
        images=[d.get('page_image', '') if is_open(d) else '' for d in cluster],
        uid=[d.get('_es_id', '') for d in cluster],
        corpus=[d.get('corpus', '') for d in cluster],
        search_term=search_term,
        cluster_id=cluster_id,
        total=total,
        page=page,
        page_count=page_count,
        first=first,
        focus=focus,
    )


_SMART_QUOTE_MAP = str.maketrans({
    "“": '"', "”": '"', "„": '"', "‟": '"',
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "«": '"', "»": '"',
})


def _normalize_quotes(s: str) -> str:
    return s.translate(_SMART_QUOTE_MAP) if s else s


def extract_filters(query):
    filters = {}

    location_match = re.search(r"location:'([^']*)'", query)
    if location_match:
        filters['location'] = location_match.group(1)

    year_match = re.search(r"year:(\d{4})", query)
    if year_match:
        filters['year'] = int(year_match.group(1))
    
    
    cluster_match = re.search(r"cluster:'(\d+)'", query)
    if cluster_match:
        filters['cluster'] = int(cluster_match.group(1))

    id_match = re.search(r'\bid:"([^"]+)"|\bid:(\S+)', query)
    if id_match:
        filters['id'] = id_match.group(1) or id_match.group(2)

    parsed_query = query
    if 'location' in filters:
        parsed_query = re.sub(r"location:'[^']*'", '', parsed_query)
    if 'year' in filters:
        parsed_query = re.sub(r"\s*year:\d{4}\s*", ' ', parsed_query)
    if 'cluster' in filters:
        parsed_query = re.sub(r"cluster:'\d+'", ' ', parsed_query)
    if 'id' in filters:
        parsed_query = re.sub(r'\bid:"[^"]+"|\bid:\S+', '', parsed_query)

    parsed_query = parsed_query.strip()
    parsed_query = re.sub(r'\s+(AND|OR)\s+$', '', parsed_query)

    return filters, parsed_query



def _parse_pct_from_page_image(url: str):
    m = re.search(r"/pct:([\d.]+),([\d.]+),([\d.]+),([\d.]+)/", url or "")
    if not m:
        return None
    return dict(x=float(m.group(1)), y=float(m.group(2)),
                w=float(m.group(3)), h=float(m.group(4)))


def _extract_iiif_image_id(page_image_url: str) -> str | None:
    """
    Extract the IIIF image identifier (page-specific segment) from a page_image URL.

    URL formats:
      tile.loc.gov/.../service:ndnp:...:0057/pct:.../full/0/default.jpg
      chroniclingamerica.loc.gov/.../service%2F...%2F0033.jp2/pct:.../full/0/default.jpg

    Returns e.g. "0057" or "0033".
    """
    if not page_image_url:
        return None
    parts = page_image_url.split("/pct:")
    if len(parts) < 2:
        return None
    service_url = parts[0].rstrip("/")
    last_segment = service_url.split("/")[-1]
    last_segment = urllib.parse.unquote(last_segment)
    # strip .jp2 or similar extension
    last_segment = last_segment.split(".")[0]
    # handle colon-separated (service:ndnp:...:0057) -> take after last colon
    if ":" in last_segment:
        last_segment = last_segment.rsplit(":", 1)[-1]
    return last_segment if last_segment else None



def _ia_canvas_id_from_manifest(manifest_id: str, seq: int):
    url = f"https://iiif.archive.org/iiif/3/{manifest_id}/manifest.json"
    r = requests.get(url, timeout=30)
    r.raise_for_status()
    data = r.json()
    items = data.get("items", [])
    if seq < 0 or seq >= len(items):
        raise IndexError(f"Canvas index {seq} out of range (0..{len(items)-1})")
    canvas = items[seq]
    return canvas["id"], canvas.get("width"), canvas.get("height")
    

def _lccn_from_series(series: str) -> str:
    """Extract "sn83030212" from a series value like "/lccn/sn83030212"."""
    if not series:
        raise ValueError("Missing series")
    parts = series.strip("/").split("/")
    if len(parts) < 2 or parts[0] != "lccn":
        raise ValueError(f"Unexpected series format: {series}")
    return parts[1]


# Browser-like UA; LOC's data API (?fo=json) tolerates this, its manifest.json
# endpoints are now behind a Cloudflare bot challenge and cannot be proxied.
_LOC_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


_LOC_TILE_PREFIX = "https://tile.loc.gov/image-services/iiif/"
_LOC_IMAGE_CACHE = pathlib.Path(os.getenv("LOC_IMAGE_CACHE", "/tmp/loc-image-cache"))
_LOC_IMAGE_CACHE.mkdir(parents=True, exist_ok=True)
_LOC_IMAGE_CACHE_MAX_BYTES = int(os.getenv("LOC_IMAGE_CACHE_MAX_MB", "1024")) * 1024 * 1024
_CACHE_PRUNE_INTERVAL = 600  # seconds between size checks
_cache_prune_lock = threading.Lock()
_cache_pruned_at = 0.0

# Set CANONICAL_BASE_URL (e.g. https://clusters.viraltexts.org) to stop absolute URLs
# from following whatever Host header a request carries.
_CANONICAL_BASE_URL = os.getenv("CANONICAL_BASE_URL", "").strip().rstrip("/")
# Cached manifests store this placeholder instead of a host; the real base is filled in
# per response, so one request with a spoofed Host can't poison the cache for everyone.
_BASE_PLACEHOLDER = "__VT_BASE__"


def _external_base() -> str:
    """Public origin for this app (force https; the site is served over TLS)."""
    if _CANONICAL_BASE_URL:
        return _CANONICAL_BASE_URL
    base = request.host_url.rstrip("/")
    if base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    return base


def _atomic_write(path: pathlib.Path, data: bytes) -> None:
    """Write via a temp file + rename so concurrent readers never see a partial file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_cache(path: pathlib.Path):
    """Return a cached file's bytes, or None if it's missing (or pruned mid-read)."""
    try:
        return path.read_bytes()
    except OSError:
        return None


def _cache_put(path: pathlib.Path, data: bytes) -> None:
    try:
        _atomic_write(path, data)
    except Exception:
        return
    _maybe_prune_cache()


def _maybe_prune_cache() -> None:
    """At most every 10 minutes, delete the oldest cached files beyond the size budget."""
    global _cache_pruned_at
    now = time.time()
    if now - _cache_pruned_at < _CACHE_PRUNE_INTERVAL or not _cache_prune_lock.acquire(blocking=False):
        return
    try:
        _cache_pruned_at = now
        entries, total = [], 0
        with os.scandir(_LOC_IMAGE_CACHE) as it:
            for entry in it:
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if entry.is_file():
                    entries.append((st.st_mtime, st.st_size, entry.path))
                    total += st.st_size
        if total <= _LOC_IMAGE_CACHE_MAX_BYTES:
            return
        entries.sort()
        for _, size, path in entries:
            try:
                os.unlink(path)
            except OSError:
                continue
            total -= size
            if total <= _LOC_IMAGE_CACHE_MAX_BYTES * 0.9:
                break
    except Exception:
        app.logger.exception("Image cache prune failed")
    finally:
        _cache_prune_lock.release()


def build_loc_iiif_manifest(lccn: str, date_str: str, ed: str,
                            self_url: str = None, proxy_base: str = None) -> dict:
    """
    Build a IIIF Presentation v3 manifest for a Chronicling America issue from
    LOC's item data API (?fo=json), which is still reachable, instead of LOC's
    manifest.json (now Cloudflare-challenged). Image services point at our own
    /loc-image proxy (proxy_base) so browsers never hit tile.loc.gov directly
    (which challenges them). Canvas order matches page order so the existing
    p1seq <-> canvasIndex mapping (effectiveIndex = p1seq - 1) still holds.
    """
    fo_url = f"https://www.loc.gov/item/{lccn}/{date_str}/ed-{ed}/?fo=json"
    r = requests.get(fo_url, timeout=25, headers={"User-Agent": _LOC_UA})
    r.raise_for_status()
    data = r.json()

    canvases = []
    for res in data.get("resources", []):
        for variants in res.get("files", []):
            # Pick the variant that carries a IIIF Image API info.json + full dims.
            img = next(
                (v for v in variants
                 if v.get("info") and v.get("width") and v.get("height")),
                None,
            )
            if not img:
                continue
            info_url = img["info"]                          # .../iiif/{service_id}/info.json
            tile_base = info_url.rsplit("/info.json", 1)[0]  # .../iiif/{service_id}
            if proxy_base and info_url.startswith(_LOC_TILE_PREFIX):
                service_id = info_url[len(_LOC_TILE_PREFIX):].rsplit("/info.json", 1)[0]
                image_base = f"{proxy_base}/{service_id}"
            else:
                image_base = tile_base
            w = int(img["width"])
            h = int(img["height"])
            canvas_id = f"{tile_base}/canvas"
            canvases.append({
                "id": canvas_id,
                "type": "Canvas",
                "width": w,
                "height": h,
                "items": [{
                    "id": f"{canvas_id}/page",
                    "type": "AnnotationPage",
                    "items": [{
                        "id": f"{canvas_id}/page/anno",
                        "type": "Annotation",
                        "motivation": "painting",
                        "target": canvas_id,
                        "body": {
                            "id": f"{image_base}/full/full/0/default.jpg",
                            "type": "Image",
                            "format": "image/jpeg",
                            "width": w,
                            "height": h,
                            "service": [{
                                "id": image_base,
                                "type": "ImageService2",
                                "profile": "http://iiif.io/api/image/2/level2.json",
                            }],
                        },
                    }],
                }],
            })

    if not canvases:
        raise ValueError(f"No canvases built from {fo_url}")

    return {
        "@context": "http://iiif.io/api/presentation/3/context.json",
        "id": self_url or fo_url,
        "type": "Manifest",
        "label": {"none": [f"{lccn} {date_str} ed-{ed}"]},
        "items": canvases,
    }


@app.get("/ca-manifest/<lccn>/<date>/<ed>.json")
def ca_manifest(lccn, date, ed):
    """
    Serve a self-hosted IIIF manifest for a Chronicling America issue.

    The built manifest is disk-cached: LOC's ?fo=json can take tens of seconds
    when throttled, so we build it once per issue and reuse it thereafter. The cached
    copy holds a placeholder instead of our hostname (see _BASE_PLACEHOLDER).
    """
    cache_file = _LOC_IMAGE_CACHE / (
        hashlib.sha256(f"manifest-v2:{lccn}:{date}:{ed}".encode("utf-8")).hexdigest()
        + ".manifest.json"
    )

    cached = _read_cache(cache_file)
    manifest_text = cached.decode("utf-8") if cached else None

    if manifest_text is None:
        try:
            self_url = _BASE_PLACEHOLDER + url_for("ca_manifest", lccn=lccn, date=date, ed=ed)
            proxy_base = f"{_BASE_PLACEHOLDER}/loc-image"
            manifest_text = json.dumps(build_loc_iiif_manifest(lccn, date, ed, self_url, proxy_base))
            _cache_put(cache_file, manifest_text.encode("utf-8"))
        except Exception as e:
            resp = make_response(jsonify({"error": f"manifest build failed: {e}"}), 502)
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp

    resp = make_response(manifest_text.replace(_BASE_PLACEHOLDER, _external_base()))
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.get("/loc-image/<path:rest>")
def loc_image(rest):
    """
    Proxy the tile.loc.gov IIIF Image API through our own origin. LOC now
    Cloudflare-challenges browser requests to tile.loc.gov, but server-side
    fetches succeed, so we relay them. `rest` is either "{service_id}/info.json"
    or a IIIF image request "{service_id}/{region}/{size}/{rot}/{quality}.ext".
    """
    if not rest.startswith("service:") or ".." in rest:
        abort(404)

    upstream = f"{_LOC_TILE_PREFIX}{rest}"
    headers = {"User-Agent": _LOC_UA, "Referer": "https://www.loc.gov/"}

    # info.json: rewrite the image id back to this proxy so Mirador keeps
    # requesting tiles through us rather than tile.loc.gov.
    if rest.endswith("/info.json"):
        info_cache = _LOC_IMAGE_CACHE / (
            hashlib.sha256(rest.encode("utf-8")).hexdigest() + ".info.json"
        )
        info = None
        cached = _read_cache(info_cache)
        if cached:
            try:
                info = json.loads(cached)
            except Exception:
                info = None
        if info is None:
            try:
                r = requests.get(upstream, timeout=25, headers=headers)
                r.raise_for_status()
                info = r.json()
                _cache_put(info_cache, json.dumps(info).encode("utf-8"))
            except Exception as e:
                resp = make_response(jsonify({"error": f"info fetch failed: {e}"}), 502)
                resp.headers["Access-Control-Allow-Origin"] = "*"
                return resp
        service_id = rest[:-len("/info.json")]
        proxy_id = f"{_external_base()}/loc-image/{service_id}"
        info["@id"] = proxy_id
        info["id"] = proxy_id
        resp = make_response(jsonify(info))
        resp.headers["Content-Type"] = "application/json"
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    # Image bytes: serve from disk cache when present, else fetch + cache.
    cache_key = hashlib.sha256(rest.encode("utf-8")).hexdigest()
    data_file = _LOC_IMAGE_CACHE / cache_key
    type_file = _LOC_IMAGE_CACHE / f"{cache_key}.type"
    data = _read_cache(data_file)
    if data is not None:
        ctype = (_read_cache(type_file) or b"image/jpeg").decode("utf-8", "replace")
    else:
        try:
            r = requests.get(upstream, timeout=30, headers=headers)
            r.raise_for_status()
        except Exception:
            abort(502)
        data = r.content
        ctype = r.headers.get("Content-Type", "image/jpeg")
        _cache_put(type_file, ctype.encode("utf-8"))   # type first: a tile never lacks its type
        _cache_put(data_file, data)

    resp = make_response(data)
    resp.headers["Content-Type"] = ctype
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "public, max-age=604800, immutable"
    return resp



def make_annotation(canvas_id, uniq, coords_px, label="Annotation", cluster=None, href=None):
    x = int(coords_px['x']); y = int(coords_px['y'])
    w = int(coords_px['w']); h = int(coords_px['h'])

    body = [{
        "type": "TextualBody",
        "format": "text/plain",
        "value": f"From {label} |"
    }]

    if isinstance(cluster, dict):
        cluster_id = cluster.get("id")
        cluster_count = cluster.get("count", "?")
    else:
        cluster_id = cluster
        cluster_count = None

    if cluster_id is not None:
        label_text = f"Cluster {cluster_id}"
        if cluster_count:
            label_text += f" | {cluster_count} items in cluster"
        body.append({
            "type": "TextualBody",
            "format": "text/html",
            "value": f"<a href='{href}' target='_blank' rel='noopener'>{label_text}</a>"
        })

    return {
        "type": "Annotation",
        "id": f"{canvas_id}#anno-{uniq}",
        "motivation": "commenting",
        "body": body,
        "target": f"{canvas_id}#xywh={x},{y},{w},{h}",
    }


@app.get("/annotations/<doc_id>.json")
def annotations_for_doc(doc_id):
    document = _get_document_or_404(doc_id)
    if '_source' not in document:
        abort(404)

    src         = document['_source']
    corpus      = src.get('corpus') or ''
    manifest_id = src.get('id')
    doc_own_seq = int(src.get('p1seq') or 0)
    seq         = doc_own_seq
    page_image  = src.get('page_image')
    cluster_cur = src.get('cluster')
    cluster_url = f"https://clusters.viraltexts.org/cluster/{cluster_cur}"

    requested_canvas_id = request.args.get("canvasId")
    canvas_w_arg = request.args.get("canvas_w", type=int)
    canvas_h_arg = request.args.get("canvas_h", type=int) or 0

    seq_param = request.args.get("seq")
    if seq_param is not None:
        try:
            seq = int(seq_param)
        except ValueError:
            pass

    empty_resp = lambda: (lambda r: (r.headers.__setitem__("Access-Control-Allow-Origin", "*"), r)[1])(
        make_response(jsonify({
            "@context": "http://iiif.io/api/presentation/3/context.json",
            "id": url_for("annotations_for_doc", doc_id=doc_id, _external=True),
            "type": "AnnotationPage", "items": [],
        }))
    )

    if corpus.startswith(('ca', 'acdc')):
        # Use frontend-provided canvas dims — browser fetches LOC manifests reliably,
        # server-side fetch often 403s or times out.
        if requested_canvas_id and canvas_w_arg:
            current_canvas_id = requested_canvas_id
            canvas_w, canvas_h = canvas_w_arg, canvas_h_arg
        else:
            return empty_resp()
    elif corpus.startswith('ia'):
        try:
            current_canvas_id, canvas_w, canvas_h = _ia_canvas_id_from_manifest(manifest_id, seq)
        except Exception as e:
            if requested_canvas_id and canvas_w_arg:
                current_canvas_id = requested_canvas_id
                canvas_w, canvas_h = canvas_w_arg, canvas_h_arg
            else:
                return empty_resp()
    else:
        abort(400, f"Unsupported corpus '{corpus}' for annotations")

    if requested_canvas_id:
        current_canvas_id = requested_canvas_id

    items = []
    annos = []

    if corpus.startswith(('ca', 'acdc')):
        page_boxes = es.get_boxes_for_newspaper_page(
            src.get('series'), src.get('date'), src.get('ed'), seq, include_text=False
        )
        if not page_boxes:
            # Fallback: same tile.loc.gov service prefix (p1iiif)
            p1iiif = src.get('p1iiif') or src.get('url') or ''
            manifest_prefix = p1iiif.rsplit(':', 1)[0]
            page_boxes = es.get_boxes_for_manifest_page(manifest_prefix, seq=seq, include_text=False)
    else:
        page_boxes = es.get_boxes_for_manifest_page(manifest_id, seq=seq, include_text=False)

    # Filter out documents whose page_image references a different physical page.
    # Only apply when viewing the document's own page (we have a reference image ID).
    if corpus.startswith(('ca', 'acdc')) and page_image and seq == doc_own_seq:
        doc_image_id = _extract_iiif_image_id(page_image)
        if doc_image_id:
            page_boxes = [
                box for box in page_boxes
                if not box.get("page_image")
                or _extract_iiif_image_id(box.get("page_image")) == doc_image_id
            ]

    if not page_boxes and page_image:
        pct = _parse_pct_from_page_image(page_image)
        if pct and canvas_w and canvas_h:
            items.append(make_annotation(
                current_canvas_id, f"pct-{seq}",
                {
                    'x': (pct['x'] / 100.0) * canvas_w,
                    'y': (pct['y'] / 100.0) * canvas_h,
                    'w': (pct['w'] / 100.0) * canvas_w,
                    'h': (pct['h'] / 100.0) * canvas_h,
                },
                label=src.get('source'),
                cluster=cluster_cur,
                href=cluster_url
            ))

    # One request for every box's cluster size (was one request per box).
    cluster_counts = es.get_cluster_counts(box.get("cluster") for box in page_boxes)

    for i, box in enumerate(page_boxes, start=1):
        if box.get("x") is None or box.get("y") is None or box.get("w") is None or box.get("h") is None:
            continue

        cluster_id = box.get("cluster")
        if cluster_id is None:
            continue
        cluster_count = cluster_counts.get(cluster_id, 0)
        cluster_url = url_for('get_cluster', cluster_id=cluster_id, _external=True)
        if box.get("es_id"):
            cluster_url = f"{cluster_url}?focus={box['es_id']}"

        img_w = box.get("img_w") or canvas_w
        img_h = box.get("img_h") or canvas_h

        sx = canvas_w / img_w if img_w else 1.0
        sy = canvas_h / img_h if img_h else 1.0

        coords = {
            "x": box["x"] * sx,
            "y": box["y"] * sy,
            "w": box["w"] * sx,
            "h": box["h"] * sy,
        }

        anno = make_annotation(
            current_canvas_id,
            f"box-{seq}-{i}",
            coords,
            label=box.get("label") or "Citation",
            cluster={"id": cluster_id, "count": cluster_count},
            href=cluster_url
        )
        annos.append((cluster_count, cluster_id, anno))

    annos.sort(key=lambda t: (-t[0], t[1]))

    items.extend(a for _, _, a in annos)


    anno_page = {
        "@context": "http://iiif.io/api/presentation/3/context.json",
        "id": url_for("annotations_for_doc", doc_id=doc_id, _external=True),
        "type": "AnnotationPage",
        "items": items,
    }



    resp = make_response(jsonify(anno_page))
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp



@app.get("/page-reprints/<doc_id>.json")
def page_reprints(doc_id):
    document = _get_document_or_404(doc_id)
    if '_source' not in document:
        abort(404)

    src = document['_source']
    corpus = src.get('corpus') or ''
    manifest_id = src.get('id')
    doc_own_seq = int(src.get('p1seq') or 0)
    seq = doc_own_seq

    seq_param = request.args.get("seq")
    if seq_param is not None:
        try:
            seq = int(seq_param)
        except ValueError:
            pass

    page_boxes = []
    if corpus.startswith(('ca', 'acdc')):
        page_boxes = es.get_boxes_for_newspaper_page(
            src.get('series'), src.get('date'), src.get('ed'), seq
        )
        if not page_boxes:
            p1iiif = src.get('p1iiif') or src.get('url') or ''
            manifest_prefix = p1iiif.rsplit(':', 1)[0]
            page_boxes = es.get_boxes_for_manifest_page(manifest_prefix, seq=seq)
    else:
        page_boxes = es.get_boxes_for_manifest_page(manifest_id, seq=seq)

    # Filter out documents whose page_image references a different physical page.
    # Only apply when viewing the document's own page (we have a reference image ID).
    doc_page_image = src.get('page_image')
    if corpus.startswith(('ca', 'acdc')) and doc_page_image and seq == doc_own_seq:
        doc_image_id = _extract_iiif_image_id(doc_page_image)
        if doc_image_id:
            page_boxes = [
                box for box in page_boxes
                if not box.get("page_image")
                or _extract_iiif_image_id(box.get("page_image")) == doc_image_id
            ]

    # One request for every cluster's size (was one request per cluster).
    cluster_counts = es.get_cluster_counts(box.get("cluster") for box in page_boxes)

    reprints = []
    seen_clusters = set()
    for box in page_boxes:
        cluster_id = box.get("cluster")
        if cluster_id is None or cluster_id in seen_clusters:
            continue
        seen_clusters.add(cluster_id)

        cluster_count = cluster_counts.get(cluster_id, 0)
        is_open = box.get("open") == "true"
        text = (box.get("text") or "") if is_open else ""
        snippet = text[:200] + ("..." if len(text) > 200 else "")

        reprints.append({
            "es_id": box.get("es_id"),
            "source": box.get("label") or "Unknown",
            "date": (box.get("date") or "")[:10],
            "place": box.get("place") or "",
            "cluster_id": cluster_id,
            "cluster_count": cluster_count,
            "cluster_url": url_for('get_cluster', cluster_id=cluster_id),
            "doc_url": url_for('get_document', id=box.get("es_id")) if box.get("es_id") else None,
            "open": box.get("open") or "false",
            "snippet": snippet,
        })

    reprints.sort(key=lambda r: (-r["cluster_count"], r["cluster_id"]))

    resp = make_response(jsonify({"reprints": reprints}))
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.after_request
def add_cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp
    

@app.route('/about')
def about():
    return render_template('about.html')

if __name__ == '__main__':
    # app.run(debug=True)
    app.run()