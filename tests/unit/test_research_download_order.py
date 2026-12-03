"""One-click download candidates are ordered by the discipline download priority."""

from apps.literature_mcp.server import _order_one_click_links

_LINKS = [
    {"label": "IEEE Xplore PDF Viewer", "url": "https://ieeexplore.ieee.org/x"},
    {"label": "Nature Direct PDF", "url": "https://www.nature.com/articles/x.pdf"},
    {"label": "ACL Anthology PDF", "url": "https://aclanthology.org/x.pdf"},
    {"label": "bioRxiv Direct PDF", "url": "https://www.biorxiv.org/content/x.pdf"},
]


def test_download_order_differs_by_discipline() -> None:
    cs = _order_one_click_links(_LINKS, "cs_ai")
    biomed = _order_one_click_links(_LINKS, "biomed")
    # cs_ai prioritises arXiv/OpenReview/ACL, so ACL sorts to the front here;
    # biomed prioritises Europe PMC/bioRxiv, so bioRxiv leads.
    assert cs[0]["label"].startswith("ACL Anthology")
    assert biomed[0]["label"].startswith("bioRxiv")
    assert [link["label"] for link in cs] != [link["label"] for link in biomed]


def test_download_order_is_stable_for_unknown_links() -> None:
    links = [{"label": "Landing Page", "url": "u1"}, {"label": "Another Page", "url": "u2"}]
    assert _order_one_click_links(links, "cs_ai") == links
