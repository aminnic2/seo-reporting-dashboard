import hashlib
import html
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
        # back-compat keys (older callers / tests):
        "recommended_keyword": final_keyword or "Not Available",
        "search_volume": better_volume if better_volume is not None else "Not Available",
        "keyword_status": "Needs Work" if has_better else "Healthy",
    }


_GENERIC_KW = {
    "online", "shop", "kaufen", "finden", "schweiz", "swiss", "beste", "besten", "modelle",
    "home", "page", "www", "com", "der", "die", "das", "und", "mit", "fur", "sie", "ich",
    "wie", "new", "neu", "example-shop", "jetzt", "hier", "mehr", "alle", "the", "for", "and", "with",
}


def detect_current_keyword(page: dict[str, Any]) -> dict[str, Any]:
    """Detect the keyword a page currently appears optimized for, using page evidence
    (URL slug + SEO title + H1 are the strongest signals; body repetition reinforces).
    Returns {"keyword": str, "sources": str} where ``sources`` explains the evidence."""
    url = str(page.get("url") or "").lower()
    slug = re.sub(r"^https?://[^/]+", "", url)
    slug_tokens = set(meaningful_words(slug.replace("-", " ").replace("/", " ").replace("_", " ")))
    title_tokens = set(meaningful_words(str(page.get("title") or "")))
    h1_tokens = set(meaningful_words(str(page.get("h1") or "")))
    meta_tokens = set(meaningful_words(str(page.get("meta_description") or "")))
    body_counts = Counter(meaningful_words(str(page.get("visible_text") or "")))

    candidates = {t for t in (slug_tokens | title_tokens | h1_tokens) if len(t) > 2 and t not in _GENERIC_KW}
    if not candidates:
        if body_counts:
            top = [w for w, _ in body_counts.most_common(5) if w not in _GENERIC_KW and len(w) > 2]
            if top:
                return {"keyword": top[0], "sources": "repeated body text"}
        return {"keyword": "", "sources": ""}

    def score(token: str) -> tuple[int, list[str]]:
        points, sources = 0, []
        if token in slug_tokens:
            points += 3
            sources.append("URL slug")
        if token in title_tokens:
            points += 2
            sources.append("SEO title")
        if token in h1_tokens:
            points += 2
            sources.append("H1")
        if token in meta_tokens:
            points += 1
        body_hits = body_counts.get(token, 0)
        points += min(body_hits, 5)
        if body_hits >= 3:
            sources.append("repeated body text")
        return points, sources

    scored = sorted(((token, *score(token)) for token in candidates), key=lambda item: item[1], reverse=True)
    keyword, _, sources = scored[0]
    sources_text = ", ".join(dict.fromkeys(sources)) or "page URL and title signals"
    return {"keyword": keyword, "sources": sources_text}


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


def schema_status(raw_html: str | None) -> tuple[str, str]:
    if not raw_html:
        return "Skipped / Not Available", "Raw HTML not available."
    html_l = raw_html.lower()
    found = "application/ld+json" in html_l or "itemscope" in html_l
    if found:
        return "Healthy", "Structured data markup was detected."
    return "Needs Work", "No JSON-LD or microdata was detected."


def mobile_status(raw_html: str | None) -> tuple[str, str]:
    if not raw_html:
        return "Skipped / Not Available", "Raw HTML not available."
    html_l = raw_html.lower()
    viewport = "name=\"viewport\"" in html_l or "name='viewport'" in html_l
    responsive_images = "srcset" in html_l or "sizes=" in html_l
    if viewport and responsive_images:
        return "Healthy", "Viewport and responsive image hints were detected."
    if viewport:
        return "Needs Work", "Viewport exists, but responsive image hints were not detected."
    return "Critical", "Mobile viewport tag was not detected."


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
