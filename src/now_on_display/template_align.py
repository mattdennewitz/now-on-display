"""Deterministic DOM fingerprinting, tree alignment, boilerplate subtraction, and geometry features."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable

from parsel import Selector

from .html_parse import decode_html as _decode_html, parse_html_selector

_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
_CHROME_TAGS = frozenset({"nav", "footer", "aside", "header"})
_BLOCK_TAGS = frozenset({
    "div", "p", "ul", "ol", "table", "tr", "section", "article", "dl",
    "main", "nav", "header", "footer", "aside", "form",
})
_CONTAINER_ONLY_TAGS = frozenset({
    "html", "body", "main", "ul", "ol", "dl", "table", "tbody", "thead", "tfoot",
})
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4"})
_SAFE_ATTR_VAL = re.compile(r"^[A-Za-z0-9_:-]{1,40}$")
_DATE_TOKEN = re.compile(
    r"\b(?:1[4-9]\d{2}|20\d{2})\b|\b\d{4}-\d{2}(?:-\d{2})?\b",
)
_CATALOG_SIGNAL = re.compile(
    r"(?:\b\d+(?:\.\d+)?\s*(?:×|x|by)\s*\d+(?:\.\d+)?\s*(?:cm|mm|in\.?|inches)\b"
    r"|\b(?!COVID|ISBN|ISSN|HTTP|HTML|UTF)[A-Z]{1,3}(?:[-.]\d{2,}){2,}\b"
    r"|\b\d{4}\.\d+(?:\.\d+)*\b"
    r"|\b(?:oil on canvas|oil on panel|gelatin silver|bronze|etching|lithograph|watercolor|"
    r"öl auf leinwand|huile sur toile|olieverf op doek|acquerello)\b)",
    re.I,
)
_KV_LINE = re.compile(r"^([^:\n]{2,30}):\s+(.{1,120})$")
_COOKIE_OR_MODAL = re.compile(
    r"(?:cookie[-_]?law|cookiebot|cybotcookiebot|onetrust|gdpr[-_]?cookie|cc-banner|cky-consent)",
    re.I,
)
_STATUS_BUTTON_TEXT = re.compile(
    r"\b(?:on\s+view|on\s+display|view|status|gallery|room|available|sold|not\s+on\s+view)\b",
    re.I,
)
_NEGATIVE_CUE_PATTERNS = tuple((
    cue,
    re.compile(
        r"\bsold\b(?!\s+out)" if cue == "sold" else rf"\b{re.escape(cue)}\b",
        re.I,
    ),
) for cue in (
    "past exhibition", "past exhibitions", "archived exhibition", "archived exhibitions",
    "exhibition archive", "ended", "upcoming",
    "online viewing room", "online viewing rooms", "online only", "online-only",
    "virtual exhibition", "virtual exhibitions",
    "for sale", "price on request", "sold", "loaned to", "on loan to",
    "not on view", "not on display", "off view", "off display", "no longer", "in storage",
    "comparison",
))
_MINHASH_SEEDS = tuple(f"nod-dom-mh-{i:02d}".encode() for i in range(32))
_MAX_SKELETON_PATHS = 500
_MAX_SLIM_BLOCKS = 200
_MAX_SLIM_CHARS = 12_000


def _clean(text: str) -> str:
    return " ".join(text.split())


def _tag(el) -> str:
    tag = el.tag
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _semantic_step(el) -> str:
    tag = _tag(el)
    preds = []
    for attr in ("role", "itemprop", "data-testid"):
        val = (el.attrib.get(attr) or "").strip()
        if val and _SAFE_ATTR_VAL.fullmatch(val):
            preds.append(f"@{attr}='{val}'")
    if preds:
        return f"{tag}[{' and '.join(preds)}]"
    return tag


def _skeleton_xpath(el, stop_at=None) -> str:
    parts = []
    cur = el
    while cur is not None and isinstance(cur.tag, str):
        tag = _tag(cur)
        if tag in {"html", "[document]"}:
            break
        parts.append(_semantic_step(cur))
        if cur is stop_at or tag == "body":
            break
        cur = cur.getparent()
    return "/" + "/".join(reversed(parts)) if parts else ""


def _indexed_xpath(el) -> str:
    """Structural path keeping disambiguating child index for multi-node slots."""
    parts = []
    cur = el
    while cur is not None and isinstance(cur.tag, str):
        tag = _tag(cur)
        if tag in {"html", "[document]"}:
            break
        step = _semantic_step(cur)
        parent = cur.getparent()
        if parent is not None and isinstance(parent.tag, str) and tag not in {"body", "main", "article"}:
            same = [c for c in parent if isinstance(c.tag, str) and _semantic_step(c) == step]
            if len(same) > 1:
                idx = same.index(cur) + 1
                if idx <= 12:
                    step = f"{step}[{idx}]"
        parts.append(step)
        if tag == "body":
            break
        cur = parent
    return "/" + "/".join(reversed(parts)) if parts else ""


def _minhash(paths: Iterable[str]) -> list[int]:
    encoded = sorted(set(p.encode("utf-8") for p in paths if p))
    if not encoded:
        return []
    sig = []
    for seed in _MINHASH_SEEDS:
        best = None
        for item in encoded:
            val = int.from_bytes(hashlib.blake2b(seed + item, digest_size=8).digest(), "big")
            if best is None or val < best:
                best = val
        sig.append(best)
    return sig


def dom_similarity(shingles_a: list[int], shingles_b: list[int]) -> float:
    """Estimate Jaccard similarity across two 32-lane MinHash signatures."""
    if not shingles_a or not shingles_b or len(shingles_a) != len(shingles_b):
        return 0.0
    matches = sum(a == b for a, b in zip(shingles_a, shingles_b))
    return round(matches / len(shingles_a), 4)


def _child_signature(el) -> tuple[str, tuple[str, ...]]:
    child_tags = tuple(_tag(c) for c in el if isinstance(c.tag, str) and _tag(c) not in _SKIP_TAGS)[:4]
    return (_tag(el), child_tags)


def _in_chrome(el) -> bool:
    nodes = []
    cur = el.getparent()
    while cur is not None and isinstance(cur.tag, str):
        nodes.append(cur)
        cur = cur.getparent()
    in_content = False
    for ancestor in reversed(nodes):
        tag = _tag(ancestor)
        role = ancestor.attrib.get("role")
        if tag in {"nav", "footer"} or role in {"navigation", "contentinfo"}:
            return True
        if tag in {"main", "article"} or role == "main":
            in_content = True
        elif not in_content and (tag in {"header", "aside"} or role == "complementary"):
            return True
    return False


def _node_own_and_inline_text(el) -> str:
    parts = []
    stack = [el]
    while stack:
        node = stack.pop()
        if isinstance(node, tuple):
            # Post-visit tail text marker.
            if node[0]:
                parts.append(node[0])
            continue
        if not isinstance(node.tag, str) or _tag(node) in _SKIP_TAGS:
            continue
        if node is not el and node.tail:
            stack.append((node.tail,))
        children = list(node)
        for child in reversed(children):
            stack.append(child)
        if node.text:
            parts.append(node.text)
    return _clean(" ".join(parts))


def _detect_card_grids(root) -> tuple[int, list[tuple[str, list[str], int]]]:
    """Find max repeated sibling container count outside chrome and collect container paths."""
    max_grid = 0
    containers = []
    for parent in root.iter():
        if not isinstance(parent.tag, str):
            continue
        ptag = _tag(parent)
        if ptag in _SKIP_TAGS or ptag in _CHROME_TAGS or _in_chrome(parent):
            continue
        by_sig = defaultdict(list)
        for child in parent:
            ctag = _tag(child)
            if not ctag or ctag in _SKIP_TAGS or ctag in _CHROME_TAGS:
                continue
            by_sig[_child_signature(child)].append(child)
        for (_ctag, _sub), group in by_sig.items():
            if len(group) < 3:
                continue
            # Confirm siblings look like content cards/items (have links or images or structured children).
            with_media_or_link = sum(
                1 for item in group if item.xpath(".//a[@href] | .//img")
            )
            if with_media_or_link >= 2:
                max_grid = max(max_grid, len(group))
                samples = [_node_own_and_inline_text(item)[:140] for item in group[:3]]
                samples = [s for s in samples if s]
                if samples:
                    containers.append((_skeleton_xpath(group[0]), samples, len(group)))
    return max_grid, containers


def dom_skeleton(body: bytes, content_type: str = "text/html", *, selector: Selector | None = None) -> dict:
    """Compute structural DOM fingerprint, MinHash shingles, and geometry features."""
    if not body and selector is None:
        return {}
    if selector is None:
        mime, text = _decode_html(body, content_type)
        if mime not in {"text/html", "application/xhtml+xml", ""}:
            return {}
        sel = parse_html_selector(text, mime or "text/html")
    else:
        sel = selector
    body_nodes = sel.xpath("//body")
    root = body_nodes[0].root if body_nodes else sel.root
    if root is None:
        return {}

    paths = set()
    p_word_counts = []
    anchor_chars = 0
    total_chars = 0
    total_words = 0
    kv_pairs = 0
    heading_count = 0
    img_count = 0
    visible_chunks = []

    stack = [(root, False, False, False)]
    while stack:
        el, parent_chrome, parent_anchor, parent_content = stack.pop()
        if not isinstance(el.tag, str):
            continue
        tag = _tag(el)
        if tag in _SKIP_TAGS:
            continue
        if len(paths) < _MAX_SKELETON_PATHS:
            if p := _skeleton_xpath(el):
                paths.add(p)

        role = el.attrib.get("role")
        in_content = parent_content or tag in {"main", "article"} or role == "main"
        in_chrome = (
            parent_chrome
            or tag in {"nav", "footer"}
            or role in {"navigation", "contentinfo"}
            or (not in_content and (tag in {"header", "aside"} or role == "complementary"))
        )
        in_anchor = parent_anchor or tag == "a"
        if not in_chrome:
            if tag in _HEADING_TAGS:
                heading_count += 1
            elif tag in {"img", "picture"}:
                img_count += 1
            elif tag == "dt":
                nxt = el.getnext()
                while nxt is not None and not isinstance(nxt.tag, str):
                    nxt = nxt.getnext()
                if nxt is not None and _tag(nxt) == "dd":
                    kv_pairs += 1
            elif tag == "tr":
                cells = [c for c in el if _tag(c) in {"th", "td"}]
                if len(cells) == 2:
                    kv_pairs += 1
            elif tag == "p":
                ptext = _node_own_and_inline_text(el)
                wc = len(ptext.split())
                if wc >= 5:
                    p_word_counts.append(wc)
            elif (
                tag in {"li", "span", "div"}
                and not any(_tag(c) in {"div", "p", "ul", "ol", "table"} for c in el)
                and not any(
                    _KV_LINE.fullmatch(_node_own_and_inline_text(c))
                    for c in el
                    if isinstance(c.tag, str)
                )
            ):
                leaf_txt = _node_own_and_inline_text(el)
                if _KV_LINE.fullmatch(leaf_txt):
                    kv_pairs += 1

        # Accumulate non-chrome visible words & link ratio cleanly via direct text/tail.
        if not in_chrome:
            if el.text and (cleaned := _clean(el.text)):
                visible_chunks.append(cleaned)
                total_chars += len(cleaned)
                total_words += len(cleaned.split())
                if in_anchor:
                    anchor_chars += len(cleaned)
        if not parent_chrome:
            if el.tail and (cleaned := _clean(el.tail)):
                visible_chunks.append(cleaned)
                total_chars += len(cleaned)
                total_words += len(cleaned.split())
                if parent_anchor:
                    anchor_chars += len(cleaned)
        children = list(el)
        for child in reversed(children):
            stack.append((child, in_chrome, in_anchor, in_content))

    visible_text = " ".join(visible_chunks)
    long_p_words = sum(wc for wc in p_word_counts if wc >= 25)
    avg_p_words = round(sum(p_word_counts) / len(p_word_counts), 1) if p_word_counts else 0.0
    max_p_words = max(p_word_counts, default=0)
    prose_ratio = round(long_p_words / max(1, total_words), 3) if total_words else 0.0
    link_density = round(anchor_chars / max(1, total_chars), 3) if total_chars else 0.0
    date_hits = len(_DATE_TOKEN.findall(visible_text))
    date_density = round((date_hits / max(1, total_words)) * 100, 2) if total_words else 0.0
    catalog_signals = len(_CATALOG_SIGNAL.findall(visible_text))
    card_grid_count, _ = _detect_card_grids(root)

    sorted_paths = sorted(paths)
    fp = hashlib.sha256("\n".join(sorted_paths).encode("utf-8")).hexdigest()[:16] if sorted_paths else ""
    shingles = _minhash(sorted_paths)

    geometry = {
        "p_count": len(p_word_counts),
        "avg_p_words": avg_p_words,
        "max_p_words": max_p_words,
        "prose_ratio": prose_ratio,
        "kv_pair_count": kv_pairs,
        "card_grid_count": card_grid_count,
        "date_density": date_density,
        "catalog_metadata_signals": catalog_signals,
        "link_density": link_density,
        "heading_count": heading_count,
        "img_count": img_count,
        "est_tokens": total_chars // 4,
    }

    if prose_ratio >= 0.55 and avg_p_words >= 35 and kv_pairs < 3 and card_grid_count < 4:
        archetype = "essay_or_editorial_candidate"
    elif kv_pairs >= 3 or (catalog_signals >= 2 and prose_ratio < 0.45):
        archetype = "catalog_record_candidate"
    elif card_grid_count >= 4 or (link_density >= 0.45 and total_chars >= 150):
        archetype = "listing_or_checklist_candidate"
    else:
        archetype = "mixed_or_general"

    return {
        "dom_fingerprint": fp,
        "dom_shingles": shingles,
        "dom_geometry": geometry,
        "structural_archetype": archetype,
    }


def _extract_slot_entries(
    body: bytes, content_type: str, *, selector: Selector | None = None,
) -> tuple[list[int], dict[tuple[str, str | None], str], list[tuple[str, list[str], int]]]:
    if selector is None:
        mime, text = _decode_html(body, content_type)
        if mime not in {"text/html", "application/xhtml+xml", ""}:
            return [], {}, []
        sel = parse_html_selector(text, mime or "text/html")
    else:
        sel = selector
    body_nodes = sel.xpath("//body")
    root = body_nodes[0].root if body_nodes else sel.root
    if root is None:
        return [], {}, []

    skel_paths = set()
    slots: dict[tuple[str, str | None], str] = {}

    def _anchored_sibling_xpath(el, sibling_tag: str, lbl: str) -> str:
        parent = el.getparent()
        ps = _skeleton_xpath(parent) if parent is not None else ""
        if ps and lbl and "'" not in lbl:
            return f"{ps}/{sibling_tag}[normalize-space()='{lbl}']/following-sibling::{_tag(el)}[1]"
        return _indexed_xpath(el)

    stack = [(root, False, False)]
    while stack:
        el, parent_chrome, parent_content = stack.pop()
        if not isinstance(el.tag, str):
            continue
        tag = _tag(el)
        if tag in _SKIP_TAGS or parent_chrome:
            continue
        role = el.attrib.get("role")
        in_content = parent_content or tag in {"main", "article"} or role == "main"
        in_chrome = (
            tag in {"nav", "footer"}
            or role in {"navigation", "contentinfo"}
            or (not in_content and (tag in {"header", "aside"} or role == "complementary"))
        )
        if in_chrome and tag not in {"footer", "nav"}:
            continue
        if len(skel_paths) < _MAX_SKELETON_PATHS:
            if sp := _skeleton_xpath(el):
                skel_paths.add(sp)

        if tag not in _CONTAINER_ONLY_TAGS:
            has_block_child = any(_tag(c) in (_BLOCK_TAGS | _HEADING_TAGS) for c in el)
            if not has_block_child:
                txt = _node_own_and_inline_text(el)
                if txt:
                    label = None
                    if tag in {"dd", "td"}:
                        expected_prev = "dt" if tag == "dd" else "th"
                        prev = el.getprevious()
                        while prev is not None and not isinstance(prev.tag, str):
                            prev = prev.getprevious()
                        if prev is not None and _tag(prev) == expected_prev:
                            lbl = _node_own_and_inline_text(prev)[:40]
                            label = lbl or None
                            slot_path = _anchored_sibling_xpath(el, expected_prev, lbl)
                        else:
                            slot_path = _indexed_xpath(el)
                    else:
                        slot_path = _indexed_xpath(el)
                    if slot_path:
                        slots.setdefault((slot_path, label), txt)
                continue

        for child in reversed(list(el)):
            stack.append((child, in_chrome, in_content))

    _, containers = _detect_card_grids(root)
    return _minhash(skel_paths), slots, containers


def _slot_prominence(xpath: str, label: str | None) -> tuple[int, int, str]:
    score = 0
    if "/main" in xpath or "/article" in xpath or "@role='main'" in xpath:
        score += 4
    if any(f"/{h}" in xpath for h in ("h1", "h2", "h3")):
        score += 3
    if label or "/dd" in xpath or "/td" in xpath:
        score += 3
    if "/button" in xpath or "@role='status'" in xpath:
        score += 2
    if "/nav" in xpath or "/footer" in xpath:
        score -= 5
    return (-score, len(xpath), xpath)


def _is_chrome_xpath(xpath: str) -> bool:
    in_content = False
    for seg in xpath.split("/"):
        if not seg:
            continue
        tag = seg.split("[", 1)[0]
        if tag in {"nav", "footer"} or "@role='navigation'" in seg or "@role='contentinfo'" in seg:
            return True
        if tag in {"main", "article"} or "@role='main'" in seg:
            in_content = True
        elif not in_content and (tag in {"header", "aside"} or "@role='complementary'" in seg):
            return True
    return False


def _is_status_widget(xpath: str, samples: Iterable[str] = ()) -> bool:
    if "@role='status'" in xpath or "@itemprop=" in xpath:
        return True
    if "/button" in xpath:
        return any(_STATUS_BUTTON_TEXT.search(s) for s in samples)
    return False


def align_cluster(pages: list[tuple]) -> dict:
    """Align sibling HTML pages to subtract boilerplate and expose candidate variable slots."""
    if len(pages) < 2:
        return {}
    page_data = []
    for entry in pages:
        if len(entry) == 4:
            url, body, ctype, sel = entry
        else:
            url, body, ctype = entry
            sel = None
        shingles, slots, containers = _extract_slot_entries(body, ctype, selector=sel)
        if shingles or slots:
            page_data.append((url, shingles, slots, containers))
    if len(page_data) < 2:
        return {}

    n = len(page_data)
    sims = []
    for i in range(n):
        for j in range(i + 1, n):
            sims.append(dom_similarity(page_data[i][1], page_data[j][1]))
    avg_sim = round(sum(sims) / len(sims), 3) if sims else 0.0

    by_slot = defaultdict(list)
    total_nodes = 0
    for _url, _shingles, slots, _containers in page_data:
        total_nodes += len(slots)
        for key, txt in slots.items():
            by_slot[key].append(txt)

    boilerplate_threshold = max(2, math.ceil(0.6 * n))
    boilerplate_xpaths = set()
    boilerplate_nodes = 0
    variable_slots = []
    non_bp_chars_per_page = 0

    for (xpath, label), values in by_slot.items():
        distinct = list(dict.fromkeys(values))
        is_chrome = _is_chrome_xpath(xpath)
        is_status = _is_status_widget(xpath, distinct)
        # Only chrome chrome-paths use the 60% threshold. Non-chrome slots are boilerplate
        # only when present identically across ALL n pages AND not a status widget.
        is_boilerplate = (
            (is_chrome and len(values) >= boilerplate_threshold and len(distinct) == 1)
            or (not is_chrome and len(values) == n and len(distinct) == 1 and not is_status)
        )
        if is_boilerplate:
            boilerplate_xpaths.add(xpath)
            boilerplate_nodes += len(values)
            continue
        avg_c = round(sum(len(v) for v in values) / len(values), 1)
        if len(distinct) >= 2:
            slot_kind = "varying_value"
        elif 0 < len(values) < n and not is_chrome and avg_c <= 200:
            slot_kind = "presence_indicator"
        elif len(values) == n and len(distinct) == 1 and is_status:
            slot_kind = "status_widget"
        else:
            continue
        max_c = max(len(v) for v in values)
        non_bp_chars_per_page += sum(len(v) for v in values) / n
        variable_slots.append({
            "xpath": xpath,
            "label": label,
            "slot_kind": slot_kind,
            "fill_rate": round(len(values) / n, 2),
            "avg_chars": avg_c,
            "max_chars": max_c,
            "samples": [v[:120] for v in distinct[:3]],
        })

    variable_slots.sort(key=lambda item: _slot_prominence(item["xpath"], item["label"]))
    variable_slots = variable_slots[:20]

    container_agg = defaultdict(list)
    for _url, _shingles, _slots, containers in page_data:
        for cpath, samples, count in containers:
            container_agg[cpath].append((count, samples))
    repeated_containers = []
    for cpath, entries in sorted(container_agg.items(), key=lambda kv: -len(kv[1]))[:5]:
        avg_cnt = round(sum(cnt for cnt, _ in entries) / len(entries), 1)
        merged_samples = []
        for _, s_list in entries:
            for s in s_list:
                if s not in merged_samples and len(merged_samples) < 3:
                    merged_samples.append(s[:120])
        repeated_containers.append({
            "container_xpath": cpath,
            "avg_item_count": avg_cnt,
            "samples": merged_samples,
        })

    boilerplate_ratio = round(boilerplate_nodes / max(1, total_nodes), 3)
    atomic_count = sum(1 for s in variable_slots if s["avg_chars"] <= 120)
    prose_count = sum(1 for s in variable_slots if s["avg_chars"] > 300)

    if avg_sim < 0.55:
        regularity = "heterogeneous"
    elif repeated_containers and atomic_count < 3:
        regularity = "repeated_records"
    elif atomic_count >= 2 and (prose_count == 0 or atomic_count >= prose_count * 2):
        regularity = "templated_slots"
    elif prose_count >= 1 and atomic_count < 2:
        regularity = "freeform_prose"
    else:
        regularity = "mixed_template"

    return {
        "pages_aligned": n,
        "dom_similarity_avg": avg_sim,
        "boilerplate_ratio": boilerplate_ratio,
        "boilerplate_xpaths": sorted(boilerplate_xpaths)[:50],
        "atomic_slot_count": atomic_count,
        "prose_slot_count": prose_count,
        "template_regularity": regularity,
        "slimmed_avg_tokens": int(non_bp_chars_per_page // 4),
        "variable_slots": variable_slots,
        "repeated_record_containers": repeated_containers,
    }


def slim_for_model(
    url: str,
    body: bytes,
    content_type: str = "text/html",
    *,
    boilerplate_xpaths: Iterable[str] = (),
    selector: Selector | None = None,
) -> dict:
    """Produce a context-safe, boilerplate-subtracted block view of an HTML page."""
    if selector is None:
        mime, text = _decode_html(body, content_type)
        if mime not in {"text/html", "application/xhtml+xml", ""}:
            return {"context_envelope": {"url": url}, "blocks": [], "content_shingle_hash": "", "est_tokens": 0}
        sel = parse_html_selector(text, mime or "text/html")
    else:
        sel = selector
    bp_set = set(boilerplate_xpaths)
    title = _clean(" ".join(sel.xpath("//title/text()").getall()))
    breadcrumbs = [
        _clean(t) for t in sel.xpath(
            "//*[contains(translate(@aria-label,'BREADCRUMB','breadcrumb'),'breadcrumb')"
            " or contains(@class,'breadcrumb')]//a/text()"
        ).getall()
        if _clean(t)
    ][:8]
    headings = [
        _clean(" ".join(node.xpath(".//text()").getall()))
        for node in sel.xpath("//h1 | //h2 | //h3")
        if not _in_chrome(node.root) and _clean(" ".join(node.xpath(".//text()").getall()))
    ][:12]

    blocks = []
    total_chars = 0
    seen_texts = set()
    current_heading: str | None = None
    body_nodes = sel.xpath("//body")
    root = body_nodes[0].root if body_nodes else sel.root
    if root is not None:
        stack = [(root, False)]
        while stack:
            if len(blocks) >= _MAX_SLIM_BLOCKS or total_chars >= _MAX_SLIM_CHARS:
                break
            el, parent_content = stack.pop()
            if not isinstance(el.tag, str):
                continue
            tag = _tag(el)
            role = el.attrib.get("role")
            in_content = parent_content or tag in {"main", "article"} or role == "main"
            is_chrome = (
                tag in {"nav", "footer"}
                or role in {"navigation", "contentinfo"}
                or (not in_content and (tag in {"header", "aside"} or role == "complementary"))
            )
            if (
                tag in _SKIP_TAGS
                or is_chrome
                or el.attrib.get("aria-hidden") == "true"
                or "hidden" in el.attrib
                or _COOKIE_OR_MODAL.search(f"{el.attrib.get('id', '')} {el.attrib.get('class', '')}")
            ):
                continue
            if tag not in _CONTAINER_ONLY_TAGS:
                has_block_child = any(_tag(c) in (_BLOCK_TAGS | _HEADING_TAGS) for c in el)
                if not has_block_child:
                    xpath = _indexed_xpath(el)
                    if xpath not in bp_set and _skeleton_xpath(el) not in bp_set:
                        txt = _node_own_and_inline_text(el)
                        if txt:
                            if tag == "dt":
                                nxt = el.getnext()
                                while nxt is not None and not isinstance(nxt.tag, str):
                                    nxt = nxt.getnext()
                                if nxt is not None and _tag(nxt) == "dd" and _node_own_and_inline_text(nxt):
                                    continue
                            if tag == "dd":
                                prev = el.getprevious()
                                while prev is not None and not isinstance(prev.tag, str):
                                    prev = prev.getprevious()
                                if prev is not None and _tag(prev) == "dt":
                                    dt_txt = _node_own_and_inline_text(prev)
                                    if dt_txt:
                                        txt = f"{dt_txt}: {txt}"
                                    blk_role = "kv"
                                else:
                                    blk_role = "list_item"
                            elif tag in _HEADING_TAGS:
                                blk_role = "heading"
                                current_heading = txt[:160]
                            elif tag == "li":
                                blk_role = "card" if el.xpath(".//a[@href] | .//img") else "list_item"
                            elif tag == "p":
                                blk_role = "paragraph"
                            elif tag in {"button", "output"} or el.attrib.get("role") == "status":
                                blk_role = "status"
                            else:
                                blk_role = "kv" if _KV_LINE.fullmatch(txt) else "text"
                            if txt not in seen_texts:
                                seen_texts.add(txt)
                                clipped = txt[:800]
                                blocks.append({
                                    "id": f"B{len(blocks) + 1}",
                                    "role": blk_role,
                                    "xpath": xpath,
                                    "section_heading": current_heading,
                                    "text": clipped,
                                })
                                total_chars += len(clipped)
                    continue
            for child in reversed(list(el)):
                stack.append((child, in_content))

    joined_blocks = "\n".join(b["text"] for b in blocks)
    cues = [cue for cue, pattern in _NEGATIVE_CUE_PATTERNS if pattern.search(joined_blocks)]
    dates = list(dict.fromkeys(_DATE_TOKEN.findall(joined_blocks)))[:10]
    content_hash = hashlib.sha256(joined_blocks.encode("utf-8")).hexdigest() if joined_blocks else ""

    envelope = {
        "url": url,
        "title": title,
        "breadcrumbs": breadcrumbs,
        "headings": headings,
        "detected_dates": dates,
        "negative_control_cues": cues,
    }
    env_chars = len(title) + sum(len(x) for x in breadcrumbs) + sum(len(x) for x in headings)
    return {
        "context_envelope": envelope,
        "blocks": blocks,
        "content_shingle_hash": content_hash,
        "est_tokens": (total_chars + env_chars) // 4,
    }


def cluster_by_dom(page_shingles: dict[str, tuple[str, list[int]]], threshold: float = 0.80) -> list[dict]:
    """Cluster pages greedily by DOM MinHash similarity (within-site or cross-domain)."""
    clusters: list[dict] = []
    for url in sorted(page_shingles):
        fp, shingles = page_shingles[url]
        if not shingles:
            continue
        placed = False
        for cluster in clusters:
            if dom_similarity(shingles, cluster["_rep"]) >= threshold:
                cluster["urls"].append(url)
                placed = True
                break
        if not placed:
            clusters.append({"dom_fingerprint": fp, "urls": [url], "_rep": shingles})
    clusters.sort(key=lambda c: (-len(c["urls"]), c["urls"][0]))
    return [
        {
            "cluster_id": f"dom-{idx:02d}",
            "dom_fingerprint": c["dom_fingerprint"],
            "urls": c["urls"],
            "size": len(c["urls"]),
        }
        for idx, c in enumerate(clusters, 1)
    ]


def extract_feature_rows(strategy_result: dict) -> list[dict]:
    """Flatten per-page DOM geometry, recon flags, and family alignment for GBDT triage."""
    family_meta = strategy_result.get("family_meta", {})
    rows = []
    for url, page in sorted(strategy_result.get("pages", {}).items()):
        if not page.get("fetched"):
            continue
        recon = page.get("recon") or {}
        geom = recon.get("dom_geometry") or {}
        fkey = page.get("family_key")
        align = (family_meta.get(fkey) or {}).get("template_alignment") or {}
        cls = page.get("classification") or {}
        rows.append({
            "source_id": strategy_result.get("source_id"),
            "url": url,
            "family_key": fkey,
            "http_status": page.get("http_status"),
            "access_state": recon.get("access_state"),
            "render_mode": recon.get("render_mode"),
            "structural_archetype": recon.get("structural_archetype"),
            "dom_fingerprint": recon.get("dom_fingerprint"),
            "visible_text_chars": recon.get("visible_text_chars", 0),
            "embedded_json_count": len(recon.get("embedded_data", [])),
            "endpoint_count": len(recon.get("discovered_endpoints", [])),
            "p_count": geom.get("p_count", 0),
            "avg_p_words": geom.get("avg_p_words", 0.0),
            "max_p_words": geom.get("max_p_words", 0),
            "prose_ratio": geom.get("prose_ratio", 0.0),
            "kv_pair_count": geom.get("kv_pair_count", 0),
            "card_grid_count": geom.get("card_grid_count", 0),
            "date_density": geom.get("date_density", 0.0),
            "catalog_metadata_signals": geom.get("catalog_metadata_signals", 0),
            "link_density": geom.get("link_density", 0.0),
            "heading_count": geom.get("heading_count", 0),
            "img_count": geom.get("img_count", 0),
            "est_tokens": geom.get("est_tokens", 0),
            "family_regularity": align.get("template_regularity"),
            "family_boilerplate_ratio": align.get("boilerplate_ratio"),
            "family_atomic_slots": align.get("atomic_slot_count"),
            "family_prose_slots": align.get("prose_slot_count"),
            "classified_page_type": cls.get("page_type"),
        })
    return rows
