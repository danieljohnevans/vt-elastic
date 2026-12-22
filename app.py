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
import fcntl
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


# Crawlers may index cluster and document pages, but the viewer's data and image
# endpoints are for people: each crawler request there costs LOC rate-limit budget
# (150 image requests/min for the whole site) or Elasticsearch queries. Baidu's
# JavaScript-running crawler (Baiduspider-render) was loading viewers ~1,800 times an hour.
_BOT_UA_RE = re.compile(r"bot|spider|crawl|slurp", re.IGNORECASE)
_PEOPLE_ONLY_ENDPOINTS = {"loc_image", "ca_manifest", "cluster_preview", "annotations_for_doc", "page_reprints"}


@app.before_request
def keep_crawlers_out_of_viewer_endpoints():
    if request.endpoint in _PEOPLE_ONLY_ENDPOINTS and _BOT_UA_RE.search(request.headers.get("User-Agent", "")):
        return Response("Not available to crawlers; see /robots.txt\n", status=403, mimetype="text/plain")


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
        "fuzzy_prefix_length": 2,
        "fuzzy_max_expansions": 10,
        "lenient": True,
    }}


def _simple_query_clause(query: str) -> dict:
    """Fallback that never raises a syntax error: quoted phrases, +/-/|, prefix* only."""
    return {"simple_query_string": {
        "query": query,
        "fields": ["text"],
        "default_operator": "and",
        "fuzzy_prefix_length": 2,
        "fuzzy_max_expansions": 10,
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
    "aggregations.cluster-count.buckets.best_score.value",
    "aggregations.corpus-agg.buckets.key",
    "aggregations.corpus-agg.buckets.doc_count",
    "aggregations.corpus-agg.buckets.open_docs.doc_count",
    "aggregations.cluster-total.value",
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
        first_year, last_year = filters['year']
        filter_clauses.append({"range": {"date": {"gte": f"{first_year}-01-01", "lte": f"{last_year}-12-31"}}})
    if 'collection' in filters:
        codes = COLLECTION_GROUPS.get(filters['collection'], (filters['collection'],))
        filter_clauses.append({"terms": {"corpus.keyword": list(codes)}})

    # ---- Phase 1: cheap aggregations -------------------------------------
    # Facets + the FULL list of matching clusters (key, matching count, total
    # cluster size, date range) with NO per-cluster highlighting. This lets us
    # sort and paginate across every matching cluster, not just the top N.
    # The request body is identical across pages and sorts, so Elasticsearch's
    # shard request cache answers repeats (page 2, re-sorts) in well under a second.
    cluster_subaggs = {
        'total_size': {'max': {'field': 'size'}},
        'min_date': {'min': {'field': 'date'}},
        'max_date': {'max': {'field': 'date'}},
    }
    if sort_by == 'best':
        # Best-matching witness per cluster; only computed for this sort (it changes the
        # request, so the other sorts keep sharing one cached request).
        cluster_subaggs['best_score'] = {'max': {'script': {'source': '_score'}}}
    phase1_aggs = {
        'category-agg': {'terms': {'field': 'topdiv.keyword', 'size': 50}},
        'year-agg': {'date_histogram': {'field': 'date', 'calendar_interval': 'year', 'format': 'yyyy'}},
        'corpus-agg': {'terms': {'field': 'corpus.keyword', 'size': 50},
                       'aggs': {'open_docs': {'filter': {'term': {'open.keyword': 'true'}}}}},
        'cluster-total': {'cardinality': {'field': 'cluster', 'precision_threshold': 40000}},
        'cluster-count': {
            'terms': {'field': 'cluster', 'order': {'_count': 'desc'}, 'size': MAX_CLUSTERS},
            'aggs': cluster_subaggs,
        },
    }

    def run_phase1(clause):
        return es.search(body={"query": {"bool": {"must": [clause], "filter": filter_clauses}},
                               "aggs": phase1_aggs, "size": 0, "track_total_hits": True},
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

    # Facets, most reprints first (Year stays chronological).
    aggs = {
        'Location': {b['key']: b['doc_count'] for b in _agg_buckets(results, 'category-agg')},
        'Year': {
            b['key_as_string']: b['doc_count']
            for b in _agg_buckets(results, 'year-agg') if b['doc_count'] > 0
        },
        'Collection': _collection_facet(_agg_buckets(results, 'corpus-agg')),
    }
    cluster_estimate = int(((results.get('aggregations') or {}).get('cluster-total') or {}).get('value') or 0)

    # One compact row per matching cluster: (cluster id, matching reprints,
    # total reprints in cluster, min date, max date, best match score or None)
    clusters = []
    for b in _agg_buckets(results, 'cluster-count'):
        min_raw = (b.get('min_date') or {}).get('value_as_string')
        max_raw = (b.get('max_date') or {}).get('value_as_string')
        clusters.append((b['key'], b['doc_count'], int((b.get('total_size') or {}).get('value') or 0),
                         min_raw[:10] if min_raw else None, max_raw[:10] if max_raw else None,
                         (b.get('best_score') or {}).get('value')))

    # ---- Order the full cluster list, then paginate ----------------------
    def _year(value):
        return int(value[:4]) if value else float('inf')

    sort_keys = {
        "min_year":     (lambda c: _year(c[3]), False),
        "max_year":     (lambda c: _year(c[4]), False),
        "asc_count":    (lambda c: c[1], False),
        "desc_cluster": (lambda c: c[2], True),
        "asc_cluster":  (lambda c: c[2], False),
        "best":         (lambda c: (c[5] or 0, c[1]), True),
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
                "count": bucket["doc_count"],
            }

    # ---- Build the ordered results dict for this page --------------------
    clusters_results = {}
    for cid, matching, total_size, min_date, max_date, _ in page_items:
        hit = rep_by_cluster.get(cid, {})
        src = hit.get('_source', {})
        dates = cluster_date_info.get(cid, {"min_date": min_date, "max_date": max_date})
        clusters_results[cid] = [{
            'source': src.get('source'),
            'highlight': hit.get('highlight', {}),
            'date': src.get('date'),
            'count': matching,
            'open': src.get('open'),
            'doc_count': dates.get('count') or src.get('size', total_size),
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
                           cluster_estimate=cluster_estimate,
                           max_clusters=MAX_CLUSTERS,
                           chips=_filter_chips(query, filters),
                           collection_names=COLLECTION_NAMES,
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
            # LOC's manifest.json is Cloudflare-blocked and its item API rate-limits
            # us, so we serve our own manifest built from the index.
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
                           place=src.get('placeOfPublication') or '',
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
                           cluster=src.get('cluster'),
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
        place=[d.get('placeOfPublication') or '' for d in cluster],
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


# Filter tokens a query may contain (location:'X' and cluster:'N' keep their quotes).
FILTER_TOKENS = {
    'location':   r"location:'([^']*)'",
    'year':       r"\byear:(\d{4})(?:\s*-\s*(\d{4}))?",
    'cluster':    r"cluster:'(\d+)'",
    'collection': r"\bcollection:([\w-]+)",
    'id':         r'\bid:"([^"]+)"|\bid:(\S+)',
}

# Friendly names for the `corpus` codes (shown in the Collection facet and chips).
COLLECTION_NAMES = {
    'ca': 'Chronicling America',
    'ca-new': 'Chronicling America (ca-new)',
    'acdc': 'Chronicling America (acdc)',
    'gtr': 'Chronicling America (gtr)',
    'trove': 'Trove (Australia)',
    'europeana': 'Europeana Newspapers',
    'ia': 'Internet Archive',
    'txdn': 'Portal to Texas History',
    'ddd': 'Delpher (Netherlands)',
    'digitalnc': 'DigitalNC',
    'panewsarchive': 'Pennsylvania Newspaper Archive',
    'oregonnews': 'Historic Oregon Newspapers',
    'nebnewspapers': 'Nebraska Newspapers',
    'sbb': 'Staatsbibliothek zu Berlin',
    'onb': 'ANNO (Austrian National Library)',
    'finnish': 'National Library of Finland',
    'moa': 'Making of America',
    'gale-us': 'Gale 19th-Century U.S. Newspapers',
    'gale-uk': 'Gale British Library Newspapers',
    'tda': 'The Times Digital Archive',
    'aps': 'ProQuest American Periodicals',
}


# Collections offered as one filter: `collection:ca` covers every Chronicling America code.
COLLECTION_GROUPS = {'ca': ('ca', 'ca-new', 'acdc', 'gtr')}
_COLLECTION_GROUP_OF = {code: group for group, codes in COLLECTION_GROUPS.items() for code in codes}


def collection_name(code):
    return COLLECTION_NAMES.get(code, code)


def extract_filters(query):
    """Pull the filter tokens out of a query: returns (filters, the remaining text query)."""
    filters = {}

    m = re.search(FILTER_TOKENS['location'], query)
    if m:
        filters['location'] = m.group(1)

    m = re.search(FILTER_TOKENS['year'], query)
    if m:
        y1, y2 = int(m.group(1)), int(m.group(2) or m.group(1))
        filters['year'] = (min(y1, y2), max(y1, y2))

    m = re.search(FILTER_TOKENS['cluster'], query)
    if m:
        filters['cluster'] = int(m.group(1))

    m = re.search(FILTER_TOKENS['collection'], query)
    if m:
        filters['collection'] = m.group(1)

    m = re.search(FILTER_TOKENS['id'], query)
    if m:
        filters['id'] = m.group(1) or m.group(2)

    parsed_query = query
    for kind in filters:
        parsed_query = re.sub(FILTER_TOKENS[kind], ' ', parsed_query)

    parsed_query = re.sub(r'\s+', ' ', parsed_query).strip()
    parsed_query = re.sub(r'\s+(AND|OR)\s*$', '', parsed_query)
    parsed_query = re.sub(r'^(AND|OR)\s+', '', parsed_query)

    return filters, parsed_query


def _collection_facet(buckets) -> dict:
    """
    {collection: matching reprints}, most first. The Chronicling America codes are merged
    into one entry (COLLECTION_GROUPS), and proprietary collections (Gale, ProQuest,
    The Times...) aren't offered: only collections with an open matching reprint are listed.
    """
    counts, open_counts = {}, {}
    for b in buckets:
        key = _COLLECTION_GROUP_OF.get(b['key'], b['key'])
        counts[key] = counts.get(key, 0) + b['doc_count']
        open_counts[key] = open_counts.get(key, 0) + (b.get('open_docs') or {}).get('doc_count', 0)
    shown = [(k, n) for k, n in counts.items() if open_counts[k] > 0]
    return dict(sorted(shown, key=lambda kv: -kv[1]))


def _without_filter(query: str, kind: str) -> str:
    return re.sub(r'\s+', ' ', re.sub(FILTER_TOKENS[kind], ' ', query)).strip()


@app.template_global()
def with_filter(query: str, kind: str, value) -> str:
    """The query with one filter set (replacing any existing filter of that kind)."""
    token = {
        'location': f"location:'{value}'",
        'year': f"year:{value}",
        'collection': f"collection:{value}",
    }[kind]
    return f"{token} {_without_filter(query or '', kind)}".strip()


def _filter_chips(query: str, filters: dict) -> list:
    """Removable chips for the active filters: [{'label': ..., 'query': query without it}]."""
    labels = {
        'location': lambda v: f"Location: {v}",
        'year': lambda v: f"Year: {v[0]}" if v[0] == v[1] else f"Years: {v[0]}–{v[1]}",
        'collection': lambda v: f"Collection: {collection_name(v)}",
        'cluster': lambda v: f"Cluster: {v}",
        'id': lambda v: f"ID: {v}",
    }
    return [{'label': labels[kind](filters[kind]), 'query': _without_filter(query, kind)}
            for kind in ('location', 'year', 'collection', 'cluster', 'id') if kind in filters]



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


# Browser-like UA for tile.loc.gov (LOC Cloudflare-challenges browsers there, but
# server-side fetches with this UA succeed).
_LOC_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


_LOC_TILE_PREFIX = "https://tile.loc.gov/image-services/iiif/"
_LOC_IMAGE_CACHE = pathlib.Path(os.getenv("LOC_IMAGE_CACHE", "/tmp/loc-image-cache"))
_LOC_IMAGE_CACHE.mkdir(parents=True, exist_ok=True)
_LOC_IMAGE_CACHE_MAX_BYTES = int(os.getenv("LOC_IMAGE_CACHE_MAX_MB", "4096")) * 1024 * 1024
_CACHE_PRUNE_INTERVAL = 600  # seconds between size checks
_cache_prune_lock = threading.Lock()
_cache_pruned_at = 0.0

# Set CANONICAL_BASE_URL (e.g. https://clusters.viraltexts.org) to stop absolute URLs
# from following whatever Host header a request carries.
_CANONICAL_BASE_URL = os.getenv("CANONICAL_BASE_URL", "").strip().rstrip("/")
# Cached manifests store this placeholder instead of a host; the real base is filled in
# per response, so one request with a spoofed Host can't poison the cache for everyone.
_BASE_PLACEHOLDER = "__VT_BASE__"
# ...and one for where page images come from: tile.loc.gov directly (?images=direct, each
# visitor's browser then uses its own LOC allowance) or our /loc-image proxy (the default,
# for browsers LOC won't serve).
_IMAGES_PLACEHOLDER = "__VT_IMAGES__"
_SELF_PLACEHOLDER = "__VT_SELF__"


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
                if entry.is_file() and not entry.name.startswith(".loc-"):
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


_PAGE_IMAGE_NUMBER_RE = re.compile(r"^(?P<prefix>.*:)(?P<num>\d+)$")


def _issue_canvases(pages: dict) -> list:
    """
    (seq, service_id, width, height) for an issue's pages, in order.

    `pages` holds only pages that have a witness. NDNP numbers an issue's page images
    consecutively (page 1 = ...:0022, page 2 = ...:0023, ...), so when the known pages
    agree on that numbering, the gaps (and the pages before the first known one) are
    filled in, borrowing the nearest known page's size; a page's real size only matters
    for placing boxes, and gap pages have no witnesses. Pages after the last page with
    a witness can't be inferred and are left out.
    """
    known = {}
    for seq, page in pages.items():
        iiif = page.get("iiif") or ""
        if iiif.startswith(_LOC_TILE_PREFIX) and page.get("width") and page.get("height"):
            known[seq] = (iiif[len(_LOC_TILE_PREFIX):], int(page["width"]), int(page["height"]))
    if not known:
        return []

    numbering = set()
    for seq, (sid, _, _) in known.items():
        m = _PAGE_IMAGE_NUMBER_RE.match(sid)
        numbering.add((m.group("prefix"), int(m.group("num")) - seq, len(m.group("num"))) if m else None)
    if len(numbering) != 1 or None in numbering:
        return [(seq, *known[seq]) for seq in sorted(known)]

    prefix, offset, width_digits = numbering.pop()
    canvases = []
    for seq in range(1, max(known) + 1):
        if seq in known:
            canvases.append((seq, *known[seq]))
            continue
        if offset + seq < 0:
            continue
        nearest = min(known, key=lambda k: abs(k - seq))
        _, w, h = known[nearest]
        canvases.append((seq, f"{prefix}{str(offset + seq).zfill(width_digits)}", w, h))
    return canvases


def build_issue_manifest(lccn: str, date_str: str, ed: str, self_url: str, images_base: str):
    """
    IIIF Presentation v3 manifest for a Chronicling America issue, built from our own
    index (each witness stores its page's IIIF service id, p1iiif, and pixel size).
    LOC's item API (?fo=json) rate-limits this server (HTTP 429), so we no longer call it.
    Each canvas carries `vt_seq`, the issue page number the viewer uses to look up boxes.
    Image services start with `images_base` (tile.loc.gov or our /loc-image proxy).
    Returns None if the index has no pages for the issue.
    """
    title, pages = es.get_issue_pages(f"/lccn/{lccn}", date_str, ed)
    canvases = []
    for seq, service_id, w, h in _issue_canvases(pages):
        canvas_id = f"{_LOC_TILE_PREFIX}{service_id}/canvas"
        image_base = f"{images_base}/{service_id}"
        canvases.append({
            "id": canvas_id,
            "type": "Canvas",
            "label": {"none": [f"Page {seq}"]},
            "vt_seq": seq,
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
        return None
    label = " ".join(x for x in [(title or lccn).rstrip("."), date_str] if x)
    return {
        "@context": "http://iiif.io/api/presentation/3/context.json",
        "id": self_url,
        "type": "Manifest",
        "label": {"none": [label]},
        "items": canvases,
    }


@app.get("/ca-manifest/<lccn>/<date>/<ed>.json")
def ca_manifest(lccn, date, ed):
    """
    Serve a self-hosted IIIF manifest for a Chronicling America issue, built from our
    index and disk-cached. The cached copy holds placeholders for our hostname, its own URL
    and the image source; `?images=direct` points the images at tile.loc.gov, otherwise at
    our /loc-image proxy.
    """
    cache_file = _LOC_IMAGE_CACHE / (
        hashlib.sha256(f"manifest-v4:{lccn}:{date}:{ed}".encode("utf-8")).hexdigest()
        + ".manifest.json"
    )

    cached = _read_cache(cache_file)
    manifest_text = cached.decode("utf-8") if cached else None

    if manifest_text is None:
        manifest = build_issue_manifest(lccn, date, ed, _SELF_PLACEHOLDER, _IMAGES_PLACEHOLDER)
        if manifest is None:
            resp = make_response(jsonify({"error": "no pages for this issue in the index"}), 404)
            resp.headers["Access-Control-Allow-Origin"] = "*"
            return resp
        manifest_text = json.dumps(manifest)
        _cache_put(cache_file, manifest_text.encode("utf-8"))

    base = _external_base()
    direct = request.args.get("images") == "direct"
    self_url = base + url_for("ca_manifest", lccn=lccn, date=date, ed=ed, images="direct" if direct else None)
    images_base = _LOC_TILE_PREFIX.rstrip("/") if direct else f"{base}/loc-image"
    body = (manifest_text.replace(_SELF_PLACEHOLDER, self_url)
            .replace(_IMAGES_PLACEHOLDER, images_base)
            .replace(_BASE_PLACEHOLDER, base))
    resp = make_response(body)
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


# ---- Staying inside LOC's rate limit ---------------------------------------------
# LOC allows Image Services 150 requests per minute per IP and blocks an IP that goes
# over for an hour (loc.gov/apis/json-and-yaml/working-within-limits/). Every visitor's
# page tiles and thumbnails come through this server's one IP, so upstream requests share
# a per-minute budget across all worker processes (a small locked file in the cache
# directory), and after a 429 every process waits out the block instead of extending it.
LOC_MAX_PER_MINUTE = int(os.getenv("LOC_MAX_PER_MINUTE", "120"))
_LOC_BLOCK_SECONDS = 3600
_LOC_SLOT_WAIT = 3.0  # seconds a request may wait for room in the budget
_LOC_STATE_FILE = _LOC_IMAGE_CACHE / ".loc-rate.json"


def _with_loc_state(update):
    """Run update(state, now) on the shared LOC request state under an exclusive lock."""
    with open(_LOC_STATE_FILE, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.seek(0)
            raw = f.read()
            try:
                state = json.loads(raw) if raw else {}
            except ValueError:
                state = {}
            result, changed = update(state, time.time())
            if changed:
                f.seek(0)
                f.truncate()
                f.write(json.dumps(state))
            return result
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _loc_blocked_for() -> int:
    """Seconds left on a known LOC block (0 if none)."""
    try:
        return _with_loc_state(lambda st, now: (max(0, int(st.get("blocked_until", 0) - now)), False))
    except OSError:
        return 0


def _take_loc_slot() -> bool:
    """Reserve one upstream request in the shared per-minute budget (waits briefly)."""
    deadline = time.time() + _LOC_SLOT_WAIT

    def take(st, now):
        if st.get("blocked_until", 0) > now:
            return ("blocked", 0), False
        recent = [t for t in st.get("recent", []) if now - t < 60]
        if len(recent) < LOC_MAX_PER_MINUTE:
            st["recent"] = recent + [now]
            return ("ok", 0), True
        st["recent"] = recent
        return ("full", 60 - (now - min(recent)) + 0.05), True

    while True:
        try:
            status, wait = _with_loc_state(take)
        except OSError:
            return True   # can't coordinate; don't break images over it
        if status == "ok":
            return True
        if status == "blocked" or time.time() + wait > deadline:
            return False
        time.sleep(wait)


def _note_loc_block(resp) -> None:
    try:
        wait = int(resp.headers.get("Retry-After", _LOC_BLOCK_SECONDS))
    except (TypeError, ValueError):
        wait = _LOC_BLOCK_SECONDS
    wait = min(max(wait, 60), _LOC_BLOCK_SECONDS)

    def block(st, now):
        st["blocked_until"] = max(st.get("blocked_until", 0), now + wait)
        return None, True
    try:
        _with_loc_state(block)
    except OSError:
        pass
    app.logger.warning("tile.loc.gov returned %s; pausing LOC requests for %ss", resp.status_code, wait)


def _loc_unavailable():
    resp = make_response(jsonify({"error": "LOC image server is rate-limiting us; try again shortly"}), 503)
    resp.headers["Retry-After"] = str(_loc_blocked_for() or 30)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _fetch_loc(url: str, headers: dict, timeout: int):
    """GET from tile.loc.gov inside the shared budget; None when blocked or over budget."""
    if not _take_loc_slot():
        return None
    r = requests.get(url, timeout=timeout, headers=headers)
    if r.status_code in (429, 503):
        _note_loc_block(r)
        return None
    r.raise_for_status()
    return r


# Bigger tiles than LOC advertises (512px): about 4x fewer requests per page view.
_VIEWER_TILE_SIZE = int(os.getenv("LOC_TILE_SIZE", "1024"))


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
                r = _fetch_loc(upstream, headers, 25)
                if r is None:
                    return _loc_unavailable()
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
        if _VIEWER_TILE_SIZE and info.get("tiles"):
            info["tiles"] = [{**t, "width": max(int(t.get("width") or 0), _VIEWER_TILE_SIZE)}
                             for t in info["tiles"]]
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
            r = _fetch_loc(upstream, headers, 30)
        except Exception:
            abort(502)
        if r is None:
            return _loc_unavailable()
        data = r.content
        ctype = r.headers.get("Content-Type", "image/jpeg")
        _cache_put(type_file, ctype.encode("utf-8"))   # type first: a tile never lacks its type
        _cache_put(data_file, data)

    resp = make_response(data)
    resp.headers["Content-Type"] = ctype
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "public, max-age=604800, immutable"
    return resp


_PAGE_IMAGE_RE = re.compile(
    r"^(service:[^/]+)/(?:pct:([\d.]+),([\d.]+),([\d.]+),([\d.]+)/)?")


def _thumbnail_path(doc: dict, width: int = 300):
    """
    The IIIF request (service id + region + size) for a small clipping of a witness, or
    None for non-LOC images: a 4:5
    portrait starting at the top-left of the text, so short texts show what follows them
    and column-long ones are cut, like a newspaper clipping.

    Uses the text's own box (p1x/p1y/p1w/p1h) as a percentage of p1width/p1height, which
    may be on a different pixel scale from the IIIF image (the viewer rescales the same
    way); falls back to page_image's pct region, which is often the whole column.
    """
    page_image = doc.get("page_image") or ""
    if not page_image.startswith(_LOC_TILE_PREFIX):
        return None
    m = _PAGE_IMAGE_RE.match(page_image[len(_LOC_TILE_PREFIX):])
    if not m:
        return None
    service_id = m.group(1)
    page_w, page_h = doc.get("p1width"), doc.get("p1height")
    box = [doc.get(k) for k in ("p1x", "p1y", "p1w", "p1h")]
    if page_w and page_h and all(isinstance(v, (int, float)) for v in box) and box[2] > 0:
        x, y, w = 100.0 * box[0] / page_w, 100.0 * box[1] / page_h, 100.0 * box[2] / page_w
    elif m.group(2):
        x, y, w = (float(v) for v in m.group(2, 3, 4))
    else:
        return None
    if not (0 <= x < 100 and 0 <= y < 100 and w > 0):
        return None
    w = min(w, 100.0 - x)
    aspect = float(page_w) / float(page_h) if page_w and page_h else 0.75
    h = min(w * 1.25 * aspect, 100.0 - y)
    region = "pct:" + ",".join(f"{v:.4f}".rstrip("0").rstrip(".") for v in (x, y, w, h))
    return f"{service_id}/{region}/{width},/0/default.jpg"


@app.get("/cluster-preview/<int(signed=True):cluster_id>.json")
def cluster_preview(cluster_id):
    """
    For the document viewer's side panel: how widely a text was reprinted, plus up to four
    of its earliest open Chronicling America reprints with thumbnail crops. `exclude` is
    the witness being viewed.
    """
    exclude = request.args.get("exclude") or None
    data = es.cluster_preview(cluster_id, exclude, size=24)

    # Prefer witnesses whose text box is tight (under half the page tall): their
    # thumbnails show the text itself, not a whole column. Date order within each group.
    def tight(d):
        h, page_h = d.get("p1h"), d.get("p1height")
        return bool(h and page_h and h <= 0.5 * page_h)
    candidates = [d for d in data["samples"] if tight(d)] + [d for d in data["samples"] if not tight(d)]

    samples, seen = [], set()
    for d in candidates:
        thumb = _thumbnail_path(d)
        paper_day = (d.get("source"), (d.get("date") or "")[:10])
        if not thumb or paper_day in seen:      # one clipping per paper and day
            continue
        seen.add(paper_day)
        samples.append({
            "source": d.get("source"),
            "place": d.get("placeOfPublication"),
            "date": (d.get("date") or "")[:10],
            # The browser loads the clipping straight from LOC (its own allowance) and
            # falls back to our proxy if LOC won't serve it.
            "thumb": _LOC_TILE_PREFIX + thumb,
            "thumb_proxy": url_for("loc_image", rest=thumb),
            "doc_url": url_for("get_document", id=d["_es_id"]),
        })
        if len(samples) == 4:
            break
    samples.sort(key=lambda s: s["date"])
    resp = jsonify({
        "cluster_id": cluster_id,
        "witnesses": data["witnesses"],
        "newspapers": data["newspapers"],
        "samples": samples,
        "cluster_url": url_for("get_cluster", cluster_id=cluster_id, focus=exclude),
    })
    resp.headers["Cache-Control"] = "public, max-age=3600"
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
            f"c{cluster_id}-box-{seq}-{i}",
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