from dotenv import load_dotenv
from elasticsearch import Elasticsearch
import os


load_dotenv()

# Fields the viewer's box queries need (text is added only for /page-reprints snippets).
BOX_FIELDS = ["id", "p1seq", "p1x", "p1y", "p1w", "p1h", "p1width", "p1height",
              "cluster", "source", "date", "placeOfPublication", "open", "page_image"]
BOX_SORT = [{"date": "asc"}, {"ref": "desc"}]

CLUSTER_FIELDS = ["page_image", "coverage", "url", "source", "text",
                  "placeOfPublication", "date", "open", "corpus", "cluster"]
# `_doc` breaks ties between witnesses with the same date (uid is not unique and ref is
# almost always 0); the index is static with no replicas, so this order is stable across
# requests, which keeps paging and the CSV export consistent.
CLUSTER_SORT = [{"date": "asc"}, {"ref": "desc"}, "_doc"]
MAX_RESULT_WINDOW = 10000  # ES default index.max_result_window; largest cluster is ~4,500


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


class Search:
    def __init__(self):
        es_host = os.getenv('ES_HOST', 'https://es.viral-texts.software.ncsa.illinois.edu')
        es_user = os.getenv('ES_USER')
        es_password = os.getenv('ES_PASSWORD')
        self.index = os.getenv('ES_INDEX', 'viral-texts')

        self.es = Elasticsearch(
            es_host,
            basic_auth=(es_user, es_password),
            verify_certs=_env_flag('ES_VERIFY_CERTS'),
            ssl_show_warn=False,
            # Keep below Apache's/gunicorn's request timeout so a slow query fails with a
            # message instead of the worker being killed. Cold searches can take ~30 s.
            request_timeout=int(os.getenv('ES_TIMEOUT', '55')),
        )

        print(f'Elasticsearch client configured for {es_host} (index {self.index})')

    def search(self, **query_args):
        return self.es.search(index=self.index, **query_args)

    def retrieve_document(self, id):
        return self.es.get(index=self.index, id=id)

    def ping(self) -> bool:
        try:
            return bool(self.es.options(request_timeout=5).ping())
        except Exception:
            return False

    def get_cluster_counts(self, cluster_ids) -> dict:
        """Return {cluster_id: number of witnesses} for many clusters in one request."""
        ids = sorted({int(c) for c in cluster_ids if c is not None})
        if not ids:
            return {}
        resp = self.search(body={
            "size": 0,
            "query": {"terms": {"cluster": ids}},
            "aggs": {"by_cluster": {"terms": {"field": "cluster", "size": len(ids)}}},
        })
        return {b["key"]: b["doc_count"] for b in resp["aggregations"]["by_cluster"]["buckets"]}

    # ---- Viewer boxes -------------------------------------------------------

    @staticmethod
    def _box(hit: dict) -> dict:
        s = hit["_source"]
        return {
            "es_id":      hit["_id"],
            "manifest_id": s.get("id"),
            "seq":        int(s.get("p1seq") or 0),
            "cluster":    s.get("cluster"),
            "label":      s.get("source") or f"Cluster {s.get('cluster')}",
            "x":          s.get("p1x"),
            "y":          s.get("p1y"),
            "w":          s.get("p1w"),
            "h":          s.get("p1h"),
            "img_w":      s.get("p1width"),
            "img_h":      s.get("p1height"),
            "date":       s.get("date"),
            "place":      s.get("placeOfPublication"),
            "open":       s.get("open"),
            "text":       s.get("text"),
            "page_image": s.get("page_image"),
        }

    def _boxes(self, query: dict, size: int, include_text: bool) -> list:
        resp = self.search(body={
            "query": query,
            "_source": BOX_FIELDS + (["text"] if include_text else []),
            "size": size,
            "sort": BOX_SORT,
        })
        return [self._box(hit) for hit in resp["hits"]["hits"]]

    def get_boxes_for_newspaper_page(self, series: str, date: str, ed: str, seq: int,
                                     size: int = 100, include_text: bool = True):
        """
        Return all bounding boxes for a specific newspaper page
        identified by series, date, edition, and page sequence.
        """
        query = {"bool": {"filter": [
            {"term": {"series.keyword": series}},
            {"term": {"date": date}},
            {"term": {"ed.keyword": str(ed)}},
            {"term": {"p1seq": seq}},
        ]}}
        return self._boxes(query, size, include_text)

    def get_boxes_for_manifest_page(self, manifest_id: str, seq: int | None = None,
                                    size: int = 100, include_text: bool = True):
        """
        Return all bounding boxes on one page of a IIIF item. `manifest_id` is either an
        Internet Archive item id (witnesses on that item share it in `id`) or, for the CA
        fallback, a tile.loc.gov service prefix taken from `p1iiif`.

        The exact `term`/`prefix` lookup takes well under a second; the old leading-
        wildcard query scans every term in the index (5-75 s) and is kept only as a
        fallback for items the exact lookup doesn't know at all.
        """
        if not manifest_id:
            return []
        seq_filter = [{"term": {"p1seq": seq}}] if seq is not None else []
        if manifest_id.startswith(("http://", "https://")):
            exact = {"prefix": {"p1iiif.keyword": manifest_id}}
        else:
            exact = {"term": {"id.keyword": manifest_id}}

        boxes = self._boxes({"bool": {"filter": [exact] + seq_filter}}, size, include_text)
        if boxes:
            return boxes
        # The item is known but this page has no witnesses: the answer really is "none".
        if seq_filter and self.es.count(index=self.index, query=exact)["count"] > 0:
            return []

        slow = {"bool": {"should": [
            {"wildcard": {"p1iiif.keyword": f"*{manifest_id}*"}},
            {"wildcard": {"url.keyword": f"*{manifest_id}*"}},
        ], "minimum_should_match": 1}}
        return self._boxes({"bool": {"must": [slow] + seq_filter}}, size, include_text)

    def get_issue_pages(self, series: str, date: str, ed: str):
        """
        Pages of one newspaper issue that have at least one witness, as
        (newspaper title, {p1seq: {"iiif": p1iiif, "width": p1width, "height": p1height}}).
        Used to build IIIF manifests without LOC's item API.
        """
        resp = self.search(body={
            "size": 0,
            "query": {"bool": {"filter": [
                {"term": {"series.keyword": series}},
                {"term": {"date": date}},
                {"term": {"ed.keyword": str(ed)}},
            ]}},
            "aggs": {"pages": {
                "terms": {"field": "p1seq", "size": 500},
                "aggs": {"page": {"top_hits": {
                    "size": 1, "_source": ["p1iiif", "p1width", "p1height", "source"],
                }}},
            }},
        })
        title, pages = None, {}
        for bucket in resp["aggregations"]["pages"]["buckets"]:
            hits = bucket["page"]["hits"]["hits"]
            if not hits:
                continue
            s = hits[0]["_source"]
            title = title or s.get("source")
            pages[int(bucket["key"])] = {"iiif": s.get("p1iiif"), "width": s.get("p1width"),
                                         "height": s.get("p1height")}
        return title, pages

    def cluster_preview(self, cluster_value, exclude_id: str | None = None, size: int = 12) -> dict:
        """
        Counts for a whole cluster plus its earliest open Chronicling America witnesses
        (those have LOC page images we can show as thumbnails), excluding one witness.
        """
        post_filter = {"bool": {
            "filter": [{"terms": {"corpus.keyword": ["ca", "ca-new", "acdc"]}},
                       {"term": {"open.keyword": "true"}}],
            "must_not": [{"ids": {"values": [exclude_id]}}] if exclude_id else [],
        }}
        resp = self.search(body={
            "size": size,
            "query": {"term": {"cluster": cluster_value}},
            "post_filter": post_filter,
            "_source": ["source", "placeOfPublication", "date", "page_image",
                        "p1x", "p1y", "p1w", "p1h", "p1width", "p1height"],
            "sort": [{"date": "asc"}, "_doc"],
            "aggs": {
                "witnesses": {"value_count": {"field": "cluster"}},
                "newspapers": {"cardinality": {"field": "source.keyword", "precision_threshold": 3000}},
            },
        })
        return {
            "witnesses": int(resp["aggregations"]["witnesses"]["value"]),
            "newspapers": int(resp["aggregations"]["newspapers"]["value"]),
            "samples": [{**hit["_source"], "_es_id": hit["_id"]} for hit in resp["hits"]["hits"]],
        }

    # ---- Clusters -------------------------------------------------------------

    def retrieve_cluster(self, cluster_value, from_: int = 0, size: int = 500):
        """Return (witnesses on this page, total witnesses in the cluster)."""
        result = self.search(body={
            "query": {"term": {"cluster": cluster_value}},
            "_source": CLUSTER_FIELDS,
            "sort": CLUSTER_SORT,
            "from": from_,
            "size": size,
            "track_total_hits": True,
        })
        docs = [{**hit["_source"], "_es_id": hit["_id"]} for hit in result["hits"]["hits"]]
        return docs, result["hits"]["total"]["value"]

    def iter_cluster(self, cluster_value, batch: int = 500):
        """Yield lists of witnesses for a whole cluster, `batch` at a time (for CSV export)."""
        from_ = 0
        while from_ < MAX_RESULT_WINDOW:
            docs, total = self.retrieve_cluster(cluster_value, from_, min(batch, MAX_RESULT_WINDOW - from_))
            if not docs:
                return
            yield docs
            from_ += len(docs)
            if from_ >= total:
                return

    def cluster_position(self, cluster_value, es_id: str):
        """0-based position of a witness in the cluster's display order, or None."""
        result = self.search(body={
            "query": {"term": {"cluster": cluster_value}},
            "_source": False,
            "sort": CLUSTER_SORT,
            "size": MAX_RESULT_WINDOW,
        })
        for i, hit in enumerate(result["hits"]["hits"]):
            if hit["_id"] == es_id:
                return i
        return None
