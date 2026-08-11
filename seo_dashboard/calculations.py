import hashlib
import html
import json
import re
from collections import Counter
from typing import Any


CALCULATION_VERSION = "seo-dashboard-v1"


STOP_WORDS = {
    "and", "the", "for", "with", "from", "that", "this", "are", "was", "were",
    "und", "der", "die", "das", "ein", "eine", "mit", "von", "fur", "auf",
    "ist", "im", "in", "zu", "den", "dem", "des",
}


PRODUCT_GROUPS = {
    "ring": {
        "page_terms": ["ring", "ringe", "rings"],
        "allow": ["ring", "ringe", "rings"],
        "block": ["creolen", "ohrringe", "halskette", "halsketten", "armband"],
    },
    "earring": {
        "page_terms": ["creolen", "ohrringe", "ohrring", "earring", "earrings"],
        "allow": ["creolen", "ohrringe", "earring", "earrings"],
        "block": ["ring", "ringe", "halskette", "halsketten", "armband"],
    },
    "necklace": {
        "page_terms": ["halskette", "halsketten", "necklace", "necklaces"],
        "allow": ["halskette", "halsketten", "necklace", "necklaces"],
        "block": ["ring", "ringe", "creolen", "ohrringe", "armband"],
    },
    "bracelet": {
        "page_terms": ["armband", "armbaender", "armband-set", "armreif", "armreifen", "bracelet", "bracelets"],
        "allow": ["armband", "armbaender", "bracelet", "bracelets"],
        "block": ["ring", "ringe", "creolen", "ohrringe", "halskette", "halsketten"],
    },
    "care": {
        "page_terms": ["reinigen", "reinige", "pflege", "pflegen", "sauber", "clean", "care"],
        "allow": ["reinigen", "pflege", "pflegen", "sauber", "clean", "care"],
        "block": ["ring", "ringe", "creolen", "ohrringe", "halskette", "halsketten", "armband"],
    },
    "broad_jewelry": {
        "page_terms": ["schmuck", "accessoires", "jewelry", "jewellery"],
        "allow": ["schmuck", "jewelry", "jewellery"],
        "block": [],
    },
}


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"<script[\s\S]*?</script>", " ", text, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def content_hash(raw_html: str | None, visible_text: str | None) -> str:
    source = raw_html or visible_text or ""
    return hashlib.md5(source.encode("utf-8", errors="ignore")).hexdigest()


def words(text: str) -> list[str]:
    return re.findall(r"[A-Za-zÀ-ÿ0-9]+", text.lower())


def meaningful_words(text: str) -> list[str]:
    return [word for word in words(text) if word not in STOP_WORDS and len(word) > 2]


def sentence_count(text: str) -> int:
    parts = [part.strip() for part in re.split(r"[.!?]+", text) if part.strip()]
    return max(1, len(parts))


def syllable_count(word: str) -> int:
    word = word.lower()
    groups = re.findall(r"[aeiouyäöü]+", word)
    return max(1, len(groups))


def flesch_score(text: str) -> float | None:
    token_list = words(text)
    if not token_list:
        return None
    sentences = sentence_count(text)
    syllables = sum(syllable_count(word) for word in token_list)
    score = 206.835 - 1.015 * (len(token_list) / sentences) - 84.6 * (syllables / len(token_list))
    return max(0.0, min(100.0, round(score, 1)))


def readability_status(score: float | None) -> str:
    if score is None:
        return "Skipped / Not Available"
    if score >= 60:
        return "Healthy"
    if score >= 40:
        return "Needs Work"
    return "Critical"


def text_html_ratio(visible_text: str, raw_html: str | None) -> float | None:
    if not raw_html:
        return None
    html_len = max(1, len(raw_html))
    return round((len(visible_text) / html_len) * 100, 2)


def status_from_ratio(ratio: float | None) -> str:
    if ratio is None:
        return "Skipped / Not Available"
    if ratio >= 10:
        return "Healthy"
    if ratio >= 5:
        return "Needs Work"
    return "Critical"


def detect_topic(page: dict[str, Any]) -> str:
    """Decide what a page is about, weighting the URL slug and title/H1 (the page's
    real subject) far above the body text. Body text on a jewelry site lists every
    category in the nav/footer, so it cannot be trusted for topic detection."""
    url = str(page.get("url") or "").lower()
    slug = re.sub(r"^https?://[^/]+", "", url)  # path only; ignore the domain
    strong = " ".join(str(page.get(key) or "") for key in ["title", "h1"]).lower()
    weak = (str(page.get("meta_description") or "") + " " + str(page.get("visible_text") or "")).lower()

    def has(text: str, term: str) -> bool:
        # whole-word match so "ring" does not match inside "ohrringe"/"creolen"
        return re.search(r"\b" + re.escape(term) + r"\b", text) is not None

    best_topic, best_score = "general", 0.0
    for topic, spec in PRODUCT_GROUPS.items():
        score = 0.0
        for term in spec["page_terms"]:
            if has(slug, term):
                score += 5.0          # URL slug = strongest signal
            if has(strong, term):
                score += 3.0          # title / H1 = strong signal
            if has(weak, term):
                score += 0.25         # body = weak (nav/footer noise)
        if score > best_score:
            best_score, best_topic = score, topic
    return best_topic if best_score >= 1.0 else "general"


def row_keyword(row: dict[str, Any]) -> str:
    for key in ["keyword", "Keyword", "search_term", "Search term", "term", "query", "column_1"]:
        value = row.get(key)
        if value:
            return str(value).strip()
    for value in row.values():
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def row_volume(row: dict[str, Any]) -> int | None:
    for key in ["monthly_search_volume", "monthly search volume", "Monthly Search Volume", "Search Volume", "search_volume", "volume", "Volume", "volume_number"]:
        value = row.get(key)
        if value is not None:
            digits = re.sub(r"[^0-9]", "", str(value))
            if digits:
                return int(digits)
    return None


def row_category(row: dict[str, Any]) -> str:
    for key in ["category target", "Category Target", "page target", "target", "category"]:
        if row.get(key):
            return str(row[key]).lower()
    return ""


def normalize_country_language(value: str | None) -> str:
    text = (value or "").lower().strip()
    aliases = {
        "switzerland": "switzerland",
        "schweiz": "switzerland",
        "swiss": "switzerland",
        "suisse": "switzerland",
        "svizzera": "switzerland",
        "ch": "switzerland",
        "german": "german",
        "deutsch": "german",
        "germany": "german",
        "de": "german",
    }
    return aliases.get(text, text)


def select_keyword(page: dict[str, Any], keyword_rows: list[dict[str, Any]], target_market: str, target_language: str) -> dict[str, Any]:
    """Decide the page's keyword targeting:
    1. Detect the *current focus keyword* from page evidence.
    2. From the uploaded keyword data, find a *category-relevant* better keyword (real
       volume only). If one exists and differs from the current keyword, recommend it.
    3. Otherwise KEEP the current keyword — never invent a keyword or a fake gap.
    The ``final_keyword`` is what later checks (density/anchors/images) must use.
    """
    topic = detect_topic(page)
    spec = PRODUCT_GROUPS.get(topic)
    cur = detect_current_keyword(page)
    current_kw = cur["keyword"]
    current_evidence = cur["sources"]
    target_country = normalize_country_language(target_market)
    target_lang = normalize_country_language(target_language)

    candidates = []
    for row in keyword_rows:
        keyword = row_keyword(row)
        if not keyword:
            continue
        keyword_l = keyword.lower()
        country = normalize_country_language(str(row.get("country") or row.get("location") or ""))
        language = normalize_country_language(str(row.get("language") or row.get("lang") or ""))
        # country/language are SOFT signals (bonus below), never a hard filter — uploaded
        # keywords are already chosen for the site, so a mistyped market must not discard them.

        # Category correctness: a ring page must not get creolen/earrings, etc.
        if spec:
            if any(block in keyword_l for block in spec["block"]):
                continue
            if not any(allow in keyword_l for allow in spec["allow"]):
                continue

        category = row_category(row)
        volume = row_volume(row) or 0
        score = 0
        if spec and any(term in keyword_l for term in spec["allow"]):
            score += 100
        if spec and any(term in category for term in spec["allow"]):
            score += 60
        haystack = " ".join(str(page.get(key) or "").lower() for key in ["url", "title", "h1", "visible_text"])
        overlap = sum(1 for token in meaningful_words(keyword_l) if token in haystack)
        score += overlap * 10
        score += min(volume, 5000) / 100
        if target_country and country == target_country:
            score += 8
        if target_lang and language == target_lang:
            score += 8
        candidates.append({"keyword": keyword, "volume": row_volume(row), "score": score, "category": category})

    best = None
    if candidates:
        best = sorted(candidates, key=lambda item: (item["score"], item["volume"] or 0, -len(item["keyword"])), reverse=True)[0]

    # A "better" keyword exists only if we found a category-relevant candidate that is
    # genuinely different from what the page already targets.
    has_better = bool(best) and best["keyword"].lower().strip() != (current_kw or "").lower().strip()
    if has_better:
        better_keyword = best["keyword"]
        better_volume = best["volume"]
        final_keyword = best["keyword"]
    else:
        better_keyword = None
        better_volume = None
        final_keyword = current_kw or (best["keyword"] if best else "")

    return {
        "topic": topic,
        "current_keyword": current_kw or "Not Available",
        "current_evidence": current_evidence or "page URL, title and body signals",
        "has_better": has_better,
        "better_keyword": better_keyword,
        "better_volume": better_volume,
        "final_keyword": final_keyword or "Not Available",
        "current_confidence": cur.get("confidence") or "Low",
        # back-compat keys (older callers / tests):
        "recommended_keyword": final_keyword or "Not Available",
        "search_volume": better_volume if better_volume is not None else "Not Available",
        "keyword_status": "Needs Work" if has_better else "Healthy",
    }


# Generic tokens that carry no keyword signal. Brand names are deliberately NOT
# listed here: a site's own brand token is project-specific and belongs in
# per-project configuration, not in a shared constant.
_GENERIC_KW = {
    "online", "shop", "kaufen", "finden", "schweiz", "swiss", "beste", "besten", "modelle",
    "home", "page", "www", "com", "der", "die", "das", "und", "mit", "fur", "sie", "ich",
    "wie", "new", "neu", "jetzt", "hier", "mehr", "alle", "the", "for", "and", "with",
}


# Transactional terms that signal a commercial-intent phrase (small tiebreaker bonus).
_COMMERCIAL_TERMS = {
    "rental", "rent", "hire", "buy", "booking", "book", "price", "prices",
    "mietwagen", "kaufen", "preis", "location", "voiture",
}


def _ngrams(tokens: list[str], nmin: int = 1, nmax: int = 4) -> list[str]:
    """Contiguous word n-grams (sizes nmin..nmax) from a token list."""
    out: list[str] = []
    n = len(tokens)
    for size in range(nmin, min(nmax, n) + 1):
        out.extend(" ".join(tokens[i:i + size]) for i in range(n - size + 1))
    return out


def detect_current_keyword(page: dict[str, Any]) -> dict[str, Any]:
    """Detect the keyword a page currently appears optimized for. Prefers meaningful 2–4
    word SEO phrases over generic single words, using URL/domain + SEO title + H1 as the
    strongest *aligned* signals (body repetition reinforces). Returns
    {"keyword", "sources", "confidence"} — extra keys are backward-compatible."""
    from urllib.parse import urlparse

    url = str(page.get("url") or "").lower()
    parsed = urlparse(url if "//" in url else "//" + url)
    domain = re.sub(r"\.[a-z.]+$", "", re.sub(r"^www\.", "", parsed.netloc))  # drop www + TLD
    slug_text = (domain + " " + parsed.path).replace("-", " ").replace("/", " ").replace("_", " ").replace(".", " ")

    slug_tokens = meaningful_words(slug_text)
    title_tokens = meaningful_words(str(page.get("title") or ""))
    h1_tokens = meaningful_words(str(page.get("h1") or ""))
    meta_tokens = meaningful_words(str(page.get("meta_description") or ""))
    body_tokens = meaningful_words(str(page.get("visible_text") or ""))
    body_joined = " ".join(body_tokens)

    slug_g = set(_ngrams(slug_tokens))
    title_g = set(_ngrams(title_tokens))
    h1_g = set(_ngrams(h1_tokens))
    meta_g = set(_ngrams(meta_tokens))

    # Candidate phrases come from the strong signals; drop pure single-word filler.
    candidates = {g for g in (slug_g | title_g | h1_g) if not (len(g.split()) == 1 and g in _GENERIC_KW)}
    if not candidates:
        body_phrases = _ngrams(body_tokens, 2, 3)
        if body_phrases:
            return {"keyword": Counter(body_phrases).most_common(1)[0][0], "sources": "repeated body text", "confidence": "Low"}
        body_words = [w for w in body_tokens if w not in _GENERIC_KW]
        if body_words:
            return {"keyword": Counter(body_words).most_common(1)[0][0], "sources": "repeated body text", "confidence": "Low"}
        return {"keyword": "", "sources": "", "confidence": "Low"}

    def score(phrase: str) -> tuple[int, list[str], bool, bool, bool]:
        ws = phrase.split()
        L = len(ws)
        pts = 0
        src: list[str] = []
        in_slug, in_title, in_h1, in_meta = phrase in slug_g, phrase in title_g, phrase in h1_g, phrase in meta_g
        if in_slug:
            pts += 3; src.append("URL/domain")
        if in_title:
            pts += 2; src.append("SEO title")
        if in_h1:
            pts += 2; src.append("H1")
        if in_meta:
            pts += 1
        hits = body_joined.count(phrase) if L > 1 else body_tokens.count(phrase)
        pts += min(hits, 5)
        if hits >= 2:
            src.append("repeated body text")
        pts += {1: 0, 2: 3, 3: 5, 4: 3}.get(L, 0)          # prefer 2–4 word phrases
        if in_slug and (in_title or in_h1):
            pts += 8                                        # URL/domain + title/H1 alignment
        elif in_title and in_h1:
            pts += 6
        if any(w in _COMMERCIAL_TERMS for w in ws):
            pts += 2                                        # commercial intent
        if L == 1:
            pts -= 3                                        # a strong phrase should beat a lone word
        return pts, src, in_slug, in_title, in_h1

    scored = sorted(((p, *score(p)) for p in candidates), key=lambda it: (it[1], len(it[0].split())), reverse=True)
    keyword, _pts, sources, in_slug, in_title, in_h1 = scored[0]
    if in_slug and (in_title or in_h1):
        confidence = "High"
    elif in_title or in_h1:
        confidence = "Medium"
    else:
        confidence = "Low"
    sources_text = ", ".join(dict.fromkeys(sources)) or "page URL and title signals"
    return {"keyword": keyword, "sources": sources_text, "confidence": confidence}


def keyword_density(visible_text: str, keyword: str) -> dict[str, Any]:
    if not keyword or keyword == "Keyword Gap":
        return {"density": None, "occurrences": None, "word_count": len(meaningful_words(visible_text))}
    text_l = visible_text.lower()
    keyword_l = keyword.lower().strip()
    word_count = len(meaningful_words(visible_text))
    if word_count == 0:
        return {"density": None, "occurrences": 0, "word_count": 0, "match_type": "no_text"}
    # 1) Exact phrase (standard keyword density).
    exact = len(re.findall(rf"\b{re.escape(keyword_l)}\b", text_l))
    occurrence_count = exact
    match_type = "exact_phrase"
    # 2) German-friendly fallback: if the exact phrase is absent, count how many page
    #    words cover the keyword's significant terms (substring catches compounds like
    #    "damenring" / "ringe"). This reflects topical coverage instead of reporting 0.
    if exact == 0:
        tokens = [t for t in meaningful_words(keyword_l) if len(t) >= 3]
        if tokens:
            page_words = meaningful_words(text_l)
            occurrence_count = sum(1 for w in page_words if any(tok in w for tok in tokens))
            match_type = "token_coverage"
    return {
        "density": round((occurrence_count / word_count) * 100, 2),
        "occurrences": occurrence_count,
        "word_count": word_count,
        "match_type": match_type,
    }


def infer_page_kind(page: dict[str, Any] | None) -> str:
    """Best-effort page kind for schema/mobile recommendations: home/product/article/page."""
    url = str((page or {}).get("url") or "").lower()
    try:
        from urllib.parse import urlparse

        path = urlparse(url).path.strip("/")
    except Exception:
        path = url
    if path in ("", "index", "home"):
        return "home"
    if re.search(r"/(produkt|product|shop|p)/|/produkte/|/products/", url):
        return "product"
    if re.search(r"/(blog|magazin|news|article|artikel|ratgeber|journal)/", url):
        return "article"
    # topic-based fallback: known product groups => product detail/category page
    if detect_topic(page or {}) in {"ring", "earring", "necklace", "bracelet"}:
        return "product"
    return "page"


# Technical/structural sub-types that are not meaningful "page schema" for the report
# (e.g. PropertyValueSpecification lives inside a SearchAction, not a real content type).
_SCHEMA_IGNORED_TYPES = {
    "propertyvaluespecification", "entrypoint", "searchaction", "readaction",
    "listitem", "propertyvalue", "quantitativevalue",
}


def detect_schema_types(raw_html: str | None) -> list[str]:
    """Return the distinct meaningful schema.org @type values found in JSON-LD + microdata."""
    if not raw_html:
        return []
    types: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str):
            name = value.rsplit("/", 1)[-1].strip()
            if name and name.lower() not in _SCHEMA_IGNORED_TYPES and name not in types:
                types.append(name)
        elif isinstance(value, list):
            for item in value:
                _add(item)

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if "@type" in node:
                _add(node["@type"])
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    # JSON-LD blocks
    for block in re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]*?)</script>', raw_html, re.I
    ):
        try:
            _walk(json.loads(block.strip()))
        except Exception:
            for m in re.findall(r'"@type"\s*:\s*"([^"]+)"', block):
                _add(m)
    # Microdata
    for m in re.findall(r'itemtype\s*=\s*["\']https?://schema\.org/([A-Za-z]+)["\']', raw_html, re.I):
        _add(m)
    return types


# --- internal link / anchor scoring ------------------------------------------
GENERIC_ANCHORS = {
    "click here", "read more", "here", "more", "shop now", "learn more", "see more",
    "view", "view all", "details", "more info", "buy now", "shop", "link",
    "ansehen", "mehr", "hier", "kaufen", "jetzt kaufen", "mehr erfahren", "weiterlesen",
    "zum produkt", "zum shop", "jetzt entdecken", "entdecken", "mehr lesen", "weiter",
}


def is_generic_anchor(anchor: str) -> bool:
    a = re.sub(r"\s+", " ", str(anchor or "").strip().lower())
    return (not a) or a in GENERIC_ANCHORS or (len(a) <= 2)


def score_anchor(anchor: str, context: str, keyword: str, topic: str = "") -> dict[str, Any]:
    """Score one internal link's anchor against a page's current keyword + topic.

    Returns {match_type, score, status, recommendation}. Match types:
    Exact keyword match / Partial keyword match / Related term match /
    Generic anchor / Irrelevant anchor.
    """
    anchor_l = re.sub(r"\s+", " ", str(anchor or "").strip().lower())
    context_l = str(context or "").lower()
    kw = str(keyword or "").strip().lower()
    kw_tokens = [t for t in meaningful_words(kw) if len(t) >= 3]
    anchor_tokens = set(meaningful_words(anchor_l))
    spec = PRODUCT_GROUPS.get(topic or "")
    topic_terms = (spec["page_terms"] if spec else [])

    context_support = bool(kw_tokens) and any(t in context_l for t in kw_tokens)
    if not context_support and topic_terms:
        context_support = any(t in context_l for t in topic_terms)

    if kw and (re.search(rf"\b{re.escape(kw)}\b", anchor_l) or kw in anchor_l.replace(" ", "")):
        match_type, score = "Exact keyword match", 95
        rec = "Good anchor. Keep it natural and avoid repeating this exact anchor everywhere."
    elif kw_tokens and any(any(tok in word for word in anchor_tokens) for tok in kw_tokens):
        overlap = sum(1 for tok in kw_tokens if any(tok in word for word in anchor_tokens))
        match_type = "Partial keyword match"
        score = min(85, 55 + 15 * overlap)
        rec = f"Anchor partially supports “{keyword}”. Consider a fuller descriptive anchor."
    elif topic_terms and any(any(t in word for word in anchor_tokens) for t in topic_terms):
        match_type, score = "Related term match", 50
        rec = f"Anchor is topically related. Where natural, include “{keyword}” in 1–2 anchors."
    elif is_generic_anchor(anchor_l):
        match_type, score = "Generic anchor", 15
        shown = anchor_l or "(empty)"
        rec = f"Replace the generic anchor “{shown}” with a descriptive anchor close to “{keyword or 'the page topic'}”."
    else:
        match_type, score = "Irrelevant anchor", 25
        rec = f"Anchor does not reflect this page's keyword “{keyword or 'Not Available'}”. Use a descriptive, relevant anchor."

    if context_support and score < 95:
        score = min(95, score + 10)

    status = "Healthy" if score >= 50 else "Needs Work"
    return {"match_type": match_type, "score": score, "status": status, "recommendation": rec}


def schema_status(raw_html: str | None, page: dict[str, Any] | None = None) -> tuple[str, str, str]:
    """(status, what_we_found, recommendation) based on the schema types actually present."""
    if not raw_html:
        return "Skipped / Not Available", "Raw HTML was not available to inspect for structured data.", "Re-crawl this page so structured data can be checked."
    types = detect_schema_types(raw_html)
    kind = infer_page_kind(page)
    has = {t.lower() for t in types}

    recs: list[str] = []
    if "breadcrumblist" in has:
        recs.append("BreadcrumbList schema is present — keep it.")
    if kind == "product":
        if "product" in has:
            recs.append("Product schema is present — keep it complete (name, image, offers, price, availability, brand).")
        else:
            recs.append("Add Product schema with name, image, offers, price, availability, and brand.")
    elif kind == "article":
        if has & {"article", "blogposting", "newsarticle"}:
            recs.append("Article schema is present — keep it.")
        else:
            recs.append("Add Article schema where appropriate (headline, author, datePublished, image).")
    elif kind == "home":
        if has & {"organization", "website", "localbusiness"}:
            recs.append("Organization/WebSite schema is present — keep it.")
        else:
            recs.append("Add Organization schema on the homepage / site-wide layout (name, logo, url, sameAs).")

    if types:
        detail = "Detected structured data: " + ", ".join(types) + "."
        if not recs:
            recs.append("Structured data is present — keep it accurate and aligned with the page content.")
        # Healthy when the page-type's expected schema is present; otherwise advisory.
        expected_present = (
            (kind == "product" and "product" in has)
            or (kind == "article" and bool(has & {"article", "blogposting", "newsarticle"}))
            or (kind == "home" and bool(has & {"organization", "website", "localbusiness"}))
            or (kind == "page")
        )
        status = "Healthy" if expected_present else "Needs Work"
    else:
        detail = "No structured data (JSON-LD or microdata) was detected in the crawled HTML."
        if not recs:
            recs.append("Add relevant schema.org structured data for this page type.")
        status = "Needs Work"
    return status, detail, " ".join(recs)


def mobile_status(raw_html: str | None, page: dict[str, Any] | None = None) -> tuple[str, str, str]:
    """(status, what_we_found, recommendation) from real viewport + responsive-image evidence."""
    if not raw_html:
        return "Skipped / Not Available", "Raw HTML was not available to inspect mobile basics.", "Re-crawl this page so mobile basics can be checked."
    vp = re.search(r'<meta[^>]+name=["\']viewport["\'][^>]*>', raw_html, re.I)
    vp_content = ""
    if vp:
        cm = re.search(r'content\s*=\s*["\']([^"\']+)["\']', vp.group(0), re.I)
        vp_content = (cm.group(1).strip() if cm else "")
    img_tags = re.findall(r"<img\b[^>]*>", raw_html, re.I)
    total_imgs = len(img_tags)
    srcset_imgs = sum(1 for t in img_tags if re.search(r"\ssrcset\s*=", t, re.I))
    has_picture = bool(re.search(r"<picture\b", raw_html, re.I))
    non_responsive = max(0, total_imgs - srcset_imgs)

    parts: list[str] = []
    if vp:
        parts.append(f"Viewport meta detected: {vp_content or 'present'}.")
    else:
        parts.append("No viewport meta tag detected.")
    if total_imgs:
        bits = [f"{srcset_imgs} of {total_imgs} images use srcset"]
        if has_picture:
            bits.append("<picture> element used")
        parts.append(" ".join(bits) + ".")
        if non_responsive and not has_picture:
            _img_word = "image" if non_responsive == 1 else "images"
            parts.append(f"{non_responsive} {_img_word} do not expose responsive hints in raw HTML.")
    else:
        parts.append("No images found on this page.")

    perf = (page or {}).get("performance_score")
    try:
        perf = float(perf) if perf is not None else None
    except (TypeError, ValueError):
        perf = None

    recs: list[str] = []
    if not vp:
        recs.append("Add a viewport meta tag (width=device-width, initial-scale=1).")
    if total_imgs and srcset_imgs == 0 and not has_picture:
        recs.append("Use srcset/sizes or <picture> for responsive images.")
    if perf is not None and perf < 50:
        recs.append("Mobile HTML basics aside, mobile performance still needs work based on PageSpeed.")
    if not recs:
        recs.append("Mobile basics are present — keep monitoring mobile performance through PageSpeed.")

    if not vp:
        status = "Critical"
    elif (total_imgs and srcset_imgs == 0 and not has_picture) or (perf is not None and perf < 50):
        status = "Needs Work"
    else:
        status = "Healthy"
    return status, " ".join(parts), " ".join(recs)


def image_alt_status(images: list[dict[str, Any]]) -> tuple[str, str, int, int]:
    if not images:
        return "Skipped / Not Available", "No image data provided.", 0, 0
    missing = 0
    for image in images:
        alt = str(image.get("alt") or "").strip()
        if not alt:
            missing += 1
    if missing == 0:
        return "Healthy", f"{len(images)} images checked. No missing alt text found.", len(images), missing
    return "Needs Work", f"{len(images)} images checked. {missing} images have missing alt text.", len(images), missing
