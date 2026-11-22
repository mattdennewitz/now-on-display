"""Replay bounded crawl policies without a live downloader, DNS, or provider I/O."""

import hashlib
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from heapq import heappop, heappush
from urllib.parse import urljoin, urlsplit
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from protego import Protego

from .budget import Attempt, Budget, ReplayClock
from .classify import CLASSIFIER_VERSION, classify
from .discovery import (
    exhibition_priority_allowed, group_pages, html_links, is_asset, json_links, looks_like_sitemap,
    path_variant, select_samples, sitemap_members, subtree, topics, url_topics,
)
from .strategy import enrich
from .urls import canonical_url, origin

_REDIRECTS = {301, 302, 303, 307, 308}
_BASELINE_TOPICS = {"collection", "exhibition", "object", "api"}
_EXTERNAL_TOPICS = {"collection", "exhibition", "api"}
_RECOGNIZED_TOPICS = {"collection", "exhibition", "object", "visit"}
# The optional link-first lane competes for the ordinary discovery budget.
# Leave sitemap inventory order, the sample reserve, and family exploration alone.
_CURRENT_LINK_QUOTA = {"landing": 1, "detail": 3}
_LIMITS = {"source_request_limit", "campaign_request_limit", "source_byte_limit", "deadline"}
_ACCESS = {
    "host_cooldown", "rate_limited", "auth_required", "robots_disallowed", "robots_unavailable",
    "redirect_origin_denied", "redirect_target_denied",
}


def _url(value, base):
    if any(char.isspace() or ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
        return None
    try:
        if urlsplit(value).scheme:
            return canonical_url(value)
        joined = urljoin(base, value)
        if value.split("#", 1)[0].endswith("?"):
            joined = joined.split("#", 1)[0].split("?", 1)[0] + "?"
        return canonical_url(joined)
    except ValueError:
        return None



@dataclass(slots=True)
class Outcome:
    attempt: Attempt | None = None
    reason: str | None = None

    @property
    def successful(self):
        return self.reason is None and self.attempt is not None and self.attempt.successful


@dataclass(slots=True)
class Page:
    parent: str | None
    topics: set = field(default_factory=set)
    candidate: bool = False
    selected: bool = False
    listing: bool = False
    fetched: bool = False
    processed: bool = False
    request_index: int | None = None
    classification: dict | None = None
    captured_at: str | None = None
    http_status: int | None = None
    final_url: str | None = None
    reason: str | None = None
    family: str | None = None
    family_parent: str | None = None

    def result(self):
        return {
            "discovered": True, "selected": self.selected, "fetched": self.fetched,
            "classification": self.classification, "request_index": self.request_index,
            "captured_at": self.captured_at, "http_status": self.http_status,
            "final_url": self.final_url, "reason": self.reason, "discovery_parent": self.parent,
            "family_key": self.family, "family_parent": self.family_parent,
        }


class _Probe:
    def __init__(self, store, archive, config, source, policy, run_id, clock, collector=None):
        self.store = store
        self.config = config
        self.source = source
        self.run_id = run_id
        self.clock = clock
        self.families_enabled = policy == "sitemap-families"
        self.classify_pages = collector is None
        self.budget = Budget(
            store, archive, config, run_id, clock,
            reserve_samples=config.sample_reserve if self.families_enabled else 0,
            collector=collector,
        )
        self.entry = source["entry_url"]
        self.origin_roots = {origin(self.entry): self.entry}
        self.robots = {}
        self.urls = set()
        self.pages = {}
        self.listings = defaultdict(set)
        self.documents = {}
        self.document_queue = deque()
        self.sitemaps_attempted = 0
        self.queries = defaultdict(set)
        self.current_links = {
            kind: (quota, []) for kind, quota in _CURRENT_LINK_QUOTA.items()
        } if config.prioritize_current_exhibitions and not self.families_enabled else {}
        self.frontier = {}
        self.classifications = {}
        self.access = {}
        self.skips = {}
        self.samples = []
        self.groups = {}
        self.stop = None
        self.truncated = False

    def _note(self, url, reason, *, detail=None):
        notes = self.access if reason in _ACCESS else self.skips
        notes.setdefault((url, reason, detail), {"url": url, "reason": reason, **({"detail": detail} if detail else {})})
        if reason in {"url_limit", "sitemap_limit", "sample_reserve"}:
            self.truncated = True

    def _pending(self, url, kind, parent, state, *, family=None, reason=None):
        self.frontier[url, kind] = {
            "url": url, "kind": kind, "discovery_parent": parent, "state": state,
            "family_key": family, "reason": reason,
        }

    def _save(self):
        if self.frontier:
            self.store.frontier(self.run_id, list(self.frontier.values()))
            self.frontier.clear()

    def _page_state(self, url, page):
        if page.selected and not page.processed:
            state = "selected"
        elif page.fetched:
            state = "fetched"
        elif page.processed:
            state = "processed"
        else:
            state = "skipped" if page.reason else "discovered"
        self._pending(url, "page", page.parent, state, family=page.family, reason=page.reason)

    def _retain(self, url, parent):
        if url not in self.urls and len(self.urls) >= self.config.url_limit:
            self._note(parent or self.entry, "url_limit")
            return False
        self.urls.add(url)
        return True

    def _variant(self, url):
        query = urlsplit(url).query
        if not query:
            return True
        queries = self.queries[path_variant(url)]
        if query not in queries and len(queries) >= 3:
            return False
        queries.add(query)
        return True

    def _add_page(self, url, parent, *, labels=None, listing=False, reason=None):
        if not self._retain(url, parent):
            return None
        page = self.pages.setdefault(url, Page(parent))
        if labels:
            page.topics.update(labels)
        if reason is None and not page.candidate:
            if not self._variant(url):
                reason = "query_variant_limit"
            else:
                page.candidate = True
                page.selected = not self.families_enabled
                page.reason = None
        if not page.candidate and reason is not None:
            page.reason = reason
            self._note(url, reason)
        if page.candidate:
            page.listing |= listing
        self._page_state(url, page)
        return page

    def _new_attempt(self, url, phase, delay, sitemap, *, required):
        if self.stop:
            return None, self.stop
        self._save()
        attempt, denial = self.budget.target(url, phase, delay=delay, is_sitemap=sitemap)
        if denial in _LIMITS:
            self._note(url, "budget_deferred", detail=denial)
            if required:
                self.stop = denial
        elif denial is not None:
            self._note(url, denial)
        return attempt, denial

    def _target(self, url, phase, delay, sitemap):
        history = [
            item for item in self.budget.by_url.get(url, ())
            if phase == "sample" or item.row["phase"] == phase
        ]
        if history:
            attempt = history[-1]
            self.budget.replay(attempt)
        else:
            attempt, denial = self._new_attempt(url, phase, delay, sitemap, required=True)
            if attempt is None:
                return Outcome(reason=denial)
            history = self.budget.by_url[url]
        if attempt.retryable and len(history) == 1 and attempt.row["phase"] == phase:
            retry, _ = self._new_attempt(url, phase, delay, sitemap, required=False)
            if retry is not None:
                attempt = retry
        if attempt.reason in {"rate_limited", "source_byte_limit", "deadline"}:
            self.stop = attempt.reason
        return Outcome(attempt, attempt.reason)

    def _robot_rules(self, base, phase):
        if base in self.robots:
            return self.robots[base]
        robots_url = base + "/robots.txt"
        outcome = self._fetch(robots_url, phase, robots=True)
        if outcome.successful:
            body = self.store.body(outcome.attempt.row["id"])
            result = Protego.parse(body.decode("utf-8-sig", errors="replace")), None
        elif outcome.attempt and outcome.attempt.row["http_status"] == 404 and not outcome.attempt.row["error"]:
            result = Protego.parse(""), None
        elif outcome.reason in _LIMITS | {"sample_reserve", "host_cooldown", "rate_limited"}:
            return None, outcome.reason
        else:
            self._note(robots_url, "robots_unavailable", detail=outcome.reason)
            result = None, "robots_unavailable"
        self.robots[base] = result
        return result

    def _fetch(self, url, phase, *, robots=False, sitemap=False):
        original_origin = origin(url)
        seen = set()
        previous = None
        for hop in range(6):
            if url in seen:
                return Outcome(previous, "redirect_loop")
            seen.add(url)
            base = origin(url)
            delay = 0
            if base not in self.origin_roots or (robots and base != original_origin):
                return Outcome(previous, "redirect_origin_denied")
            if not robots:
                parser, denial = self._robot_rules(base, phase)
                if denial is not None:
                    return Outcome(previous, denial)
                if not parser.can_fetch(url, self.config.user_agent):
                    self._note(url, "robots_disallowed")
                    return Outcome(previous, "robots_disallowed")
                delay = parser.crawl_delay(self.config.user_agent) or 0
            outcome = self._target(url, phase, delay, sitemap)
            attempt = outcome.attempt
            if attempt is None:
                return Outcome(previous, outcome.reason)
            if attempt.row["error"] or attempt.row["http_status"] not in _REDIRECTS:
                return outcome
            if hop == 5:
                return Outcome(attempt, "redirect_hop_limit")
            location = attempt.row["headers"].get("location")
            target = _url(location, url) if location else None
            if target is None or is_asset(target):
                return Outcome(attempt, "redirect_target_denied")
            if origin(target) not in self.origin_roots or (robots and origin(target) != original_origin):
                return Outcome(attempt, "redirect_origin_denied")
            if not self._variant(target):
                return Outcome(attempt, "query_variant_limit")
            previous = attempt
            url = target
        raise AssertionError("unreachable redirect state")

    def _classify(self, attempt):
        row = attempt.row
        key = row["id"]
        if key not in self.classifications:
            body = self.store.body(key)
            url, content_type = row["final_url"], row["headers"].get("content-type", "")
            digest = hashlib.sha256((url + "\0" + content_type + "\0").encode())
            digest.update(body)
            input_hash = digest.hexdigest()
            result = self.store.classification(key, input_hash, CLASSIFIER_VERSION)
            if result is None:
                result = classify(url, body, content_type).model_dump(mode="json")
                self.store.save_classification(key, input_hash, CLASSIFIER_VERSION, result)
            self.classifications[key] = result
        return self.classifications[key]

    def _fetch_page(self, url, phase, *, classify_page):
        page = self.pages[url]
        outcome = self._fetch(url, phase)
        page.reason = outcome.reason
        page.processed = outcome.reason not in _LIMITS | {"sample_reserve"}
        if (attempt := outcome.attempt) is not None:
            page.http_status = attempt.row["http_status"]
            page.captured_at = attempt.row["captured_at"]
            page.final_url = attempt.row["final_url"]
        if not outcome.successful:
            self._note(url, outcome.reason or "incomplete_response")
            self._page_state(url, page)
            return None
        page.fetched = True
        page.request_index = page.request_index or attempt.index
        if classify_page and self.classify_pages:
            page.classification = self._classify(attempt)
        self._page_state(url, page)
        if page.final_url != url:
            final = self._add_page(page.final_url, url, labels=url_topics(page.final_url))
            if final is not None:
                final.selected |= page.selected
                final.fetched = final.processed = True
                final.http_status = page.http_status
                final.captured_at = page.captured_at
                final.final_url = page.final_url
                if page.classification is not None:
                    final.classification = page.classification
                final.request_index = final.request_index or page.request_index
                final.reason = None
                self._page_state(page.final_url, final)
        return attempt

    def _within(self, url):
        root = self.origin_roots.get(origin(url))
        return root is not None and subtree(url, root)

    def _add_document(self, url, parent):
        if url in self.documents or not self._retain(url, parent):
            return
        reason = None if origin(url) in self.origin_roots else "sitemap_origin_denied"
        self.documents[url] = parent
        self._pending(url, "sitemap", parent, "skipped" if reason else "discovered", reason=reason)
        if reason:
            self._note(url, reason)
        else:
            self.document_queue.append(url)

    def _links(self, attempt, depth):
        url = attempt.row["final_url"]
        body = self.store.body(attempt.row["id"])
        content_type = attempt.row["headers"].get("content-type", "")
        mime = content_type.split(";", 1)[0].strip().lower()
        if mime.endswith(("/json", "+json")) or not mime and body.lstrip()[:1] in {b"{", b"["}:
            links = json_links(body)
        elif mime in {"", "text/html", "application/xhtml+xml"}:
            if self.current_links:
                links = html_links(body, content_type, prioritize_current_exhibitions=True)
            else:
                links = html_links(body, content_type)
        else:
            return []
        observed = defaultdict(set)
        current = {}
        parent_origin = origin(url)
        for link in links:
            target = _url(link.href, url)
            if target is None:
                self._note(url, "invalid_link")
            elif target != url:
                observed[target].update(link.explicit)
                if link.exhibition_priority and not link.api and (
                    target not in current or link.exhibition_priority == "landing"
                ):
                    current[target] = link.exhibition_priority
        eligible = []
        for target, explicit in sorted(observed.items()):
            if not self._retain(target, url):
                break
            base = origin(target)
            labels = explicit | url_topics(target)
            priority = current.get(target)
            if priority and (
                base != parent_origin or base != origin(self.entry) or not exhibition_priority_allowed(target)
            ):
                priority = None
            if priority:
                labels.add("exhibition")
            reason = None
            if is_asset(target):
                reason = "asset"
            elif base != parent_origin and not explicit & _EXTERNAL_TOPICS:
                reason = "unrelated_origin"
            elif base not in self.origin_roots:
                if len(self.origin_roots) - 1 >= self.config.cross_origin_limit:
                    reason = "cross_origin_limit"
                else:
                    self.origin_roots[base] = target
            if reason is None:
                if not self.families_enabled and not labels & _BASELINE_TOPICS:
                    reason = "not_link_first_topic"
                elif self.families_enabled and not (self._within(target) or labels):
                    reason = "out_of_scope"
            if self.families_enabled and reason is None and looks_like_sitemap(target):
                self._add_document(target, url)
                continue
            leaf = urlsplit(target).path.rstrip("/").rpartition("/")[2]
            listing = bool((topics(leaf) | (explicit if base != parent_origin else set())) & _EXTERNAL_TOPICS)
            page = self._add_page(target, url, labels=labels, listing=listing, reason=reason)
            if page is not None and reason is None and page.candidate:
                self.listings[url].add(target)
                eligible.append(target)
                if priority:
                    quota, queue = self.current_links[priority]
                    if quota:
                        heappush(queue, (target, depth))
        return eligible

    def _sitemaps(self):
        parser, _ = self._robot_rules(origin(self.entry), "discovery")
        if parser is not None:
            robots_url = origin(self.entry) + "/robots.txt"
            declared = list(parser.sitemaps)
            for value in declared or [origin(self.entry) + "/sitemap.xml"]:
                if (url := _url(value, robots_url)) is None or is_asset(url):
                    self._note(robots_url, "invalid_sitemap_url")
                else:
                    self._add_document(url, robots_url)
        self._inventory_documents()

    def _inventory_documents(self):
        while self.document_queue and not self.stop:
            url = self.document_queue.popleft()
            parent = self.documents[url]
            if self.sitemaps_attempted >= self.config.sitemap_limit:
                reason = "sitemap_limit"
            else:
                outcome = self._fetch(url, "discovery", sitemap=True)
                self.sitemaps_attempted += int(outcome.attempt is not None)
                reason = outcome.reason
                if outcome.successful:
                    response_url = outcome.attempt.row["final_url"]
                    try:
                        for is_document, value in sitemap_members(self.store.body(outcome.attempt.row["id"])):
                            target = _url(value, response_url)
                            if target is None or is_asset(target):
                                self._note(url, "invalid_sitemap_url")
                                continue
                            if target not in self.urls and len(self.urls) >= self.config.url_limit:
                                self._note(url, "url_limit")
                                break
                            if is_document:
                                self._add_document(target, url)
                            else:
                                labels = url_topics(target)
                                target_reason = None
                                if origin(target) not in self.origin_roots:
                                    target_reason = "unrelated_origin"
                                elif not self._within(target) and not labels:
                                    target_reason = "out_of_scope"
                                self._add_page(target, url, labels=labels, reason=target_reason)
                    except (ParseError, DefusedXmlException):
                        reason = "malformed_sitemap"
            if reason:
                self._note(url, reason)
            state = "discovered" if reason in _LIMITS else ("skipped" if reason else "fetched")
            self._pending(url, "sitemap", parent, state, reason=reason)

    def _discovery_order(self, level, visited, depth):
        regular = ((url, depth) for url in sorted(level - visited))
        if not self.current_links:
            yield from regular
            return
        while True:
            priority = None
            for kind, (quota, queue) in self.current_links.items():
                if not quota:
                    continue
                while queue:
                    target = heappop(queue)
                    if target[0] not in visited:
                        self.current_links[kind] = quota - 1, queue
                        priority = target
                        break
                if priority:
                    break
            item = priority or next(regular, None)
            if item is None:
                return
            if item[0] not in visited:
                yield item

    def _discover(self):
        self._add_page(self.entry, None, labels=url_topics(self.entry), listing=True)
        visited = {self.entry}
        levels = {}
        if (attempt := self._fetch_page(self.entry, "discovery", classify_page=not self.families_enabled)) is not None:
            visited.add(attempt.row["final_url"])
            if links := self._links(attempt, 1):
                levels[1] = set(links)
        if self.families_enabled and not self.stop:
            self._sitemaps()
        while levels and not self.stop:
            depth = min(levels)
            for url, observed_depth in self._discovery_order(levels.pop(depth), visited, depth):
                page = self.pages[url]
                if self.families_enabled and not page.listing:
                    continue
                visited.add(url)
                attempt = self._fetch_page(url, "discovery", classify_page=not self.families_enabled)
                if attempt is not None:
                    visited.add(attempt.row["final_url"])
                    # An expedited page's ordinary children remain at their
                    # observed depth; they do not inherit the current-link lane.
                    next_depth = observed_depth + 1
                    if links := self._links(attempt, next_depth):
                        levels.setdefault(next_depth, set()).update(links)
                if self.stop:
                    break
            if self.families_enabled and not self.stop:
                self._inventory_documents()

    def _sample(self):
        candidates = {url for url, page in self.pages.items() if page.candidate}
        recognized = {url for url in candidates if self.pages[url].topics & _RECOGNIZED_TOPICS}
        self.groups = group_pages(candidates, self.listings)
        chosen = select_samples(
            self.source["source_id"], self.groups, recognized,
            self.config.family_limit, self.config.samples_per_family,
        )
        self._save()
        self.samples = self.store.freeze_samples(self.run_id, chosen, self.clock.stamp())
        selected = {sample["url"] for sample in self.samples}
        used_families = {sample["family_key"] for sample in self.samples}
        for url, (family, parent) in self.groups.items():
            page = self.pages[url]
            page.family, page.family_parent = family, parent
            if url in selected:
                page.selected = True
                page.processed = False
            else:
                reason = "sample_limit" if family in used_families else "family_limit"
                self._note(url, reason)
                if page.reason is None:
                    page.reason = reason
            self._page_state(url, page)
        self._save()
        for sample in self.samples:
            if self.stop:
                break
            url = sample["url"]
            self._fetch_page(url, "sample", classify_page=True)

    def execute(self):
        self._discover()
        if self.families_enabled:
            self._sample()
        successful = any(page.fetched for page in self.pages.values())
        if self.stop:
            for url, page in self.pages.items():
                if page.selected and not page.processed:
                    page.reason = self.stop if self.stop not in _LIMITS else "budget_deferred"
                    self._page_state(url, page)
            status = "blocked" if self.stop == "rate_limited" and not successful else "partial"
            return status, self.stop
        if not successful:
            reasons = {page.reason for page in self.pages.values()}
            for reason in (
                "host_cooldown", "robots_unavailable", "auth_required", "robots_disallowed",
                "redirect_origin_denied", "redirect_target_denied",
            ):
                if reason in reasons:
                    return "blocked", reason
        return "completed", None

    def result(self, status, reason):
        families = {}
        for url, (key, _) in sorted(self.groups.items()):
            family = families.setdefault(key, {"urls": [], "samples": [], "mixed": False, "label": None})
            family["urls"].append(url)
        for sample in self.samples:
            key = sample["family_key"]
            families.setdefault(key, {"urls": [], "samples": [], "mixed": False, "label": None})["samples"].append(sample["url"])
        for family in families.values():
            labels = {
                result["page_type"] for url in family["samples"]
                if (result := self.pages[url].classification) is not None
            }
            family["mixed"] = len(labels) > 1
            family["label"] = next(iter(labels)) if len(labels) == 1 else None
        return {
            "schema_version": 1, "source_id": self.source["source_id"], "entry_url": self.entry,
            "institutions": self.source["institutions"], "status": status, "stop_reason": reason,
            "pages": {url: self.pages[url].result() for url in sorted(self.pages)},
            "attempts": [
                {key: attempt.row[key] for key in ("url", "phase", "http_status", "error", "bytes", "elapsed_ms")}
                for attempt in self.budget.attempts
            ],
            "samples": self.samples, "families": families,
            "access": list(self.access.values()), "skips": list(self.skips.values()),
            "inventory_truncated": self.truncated, "sitemap_documents_processed": self.sitemaps_attempted,
        }


def run_arm(store, archive, config, policy, campaign_id, collector=None):
    """Execute an archive policy, optionally filling it in an authorized collection run."""
    if policy not in {"link-first", "sitemap-families"}:
        raise ValueError("unknown replay policy")
    clock = ReplayClock(datetime.fromisoformat(store.campaign_time(campaign_id)))
    results = []
    for source in archive.sources:
        store.ensure_source(source["source_id"], source["entry_url"])
        run_id = store.run(campaign_id, source["source_id"], clock.stamp())
        result = store.strategy(run_id)
        if result is None:
            clock.now = datetime.fromisoformat(store.run_started_at(run_id))
            probe = _Probe(store, archive, config, source, policy, run_id, clock, collector)
            diagnostic = None
            try:
                status, reason = probe.execute()
            except Exception as exc:
                status, reason = "failed", "internal_error"
                diagnostic = type(exc).__name__
            result = enrich(probe.result(status, reason))
            if diagnostic is not None:
                result["diagnostic"] = diagnostic
            probe._save()
            store.finish(run_id, status, reason, clock.stamp(), result)
        results.append(result)
    return results


def run_arms(jobs, *, on_result=None):
    """Run the jobs under one normal Scrapy/Twisted process lifecycle.

    The scheduler admits every target before either reading its immutable archive
    response or invoking an explicit collector. Scrapy has no download handlers.
    """
    from scrapy import Spider, signals
    from scrapy.crawler import CrawlerProcess

    jobs = tuple(jobs)
    results = []
    errors = []

    class _Replay(Spider):
        name = "archive-replay"

        @classmethod
        def from_crawler(cls, crawler, *args, **kwargs):
            spider = super().from_crawler(crawler, *args, **kwargs)
            crawler.signals.connect(spider.replay, signal=signals.spider_opened)
            return spider

        def replay(self):
            try:
                for job in jobs:
                    records = run_arm(*job)
                    results.append(records)
                    if on_result is not None:
                        on_result(job, records)
            except Exception as exc:
                errors.append(exc)

    process = CrawlerProcess({
        "DOWNLOAD_HANDLERS_BASE": {}, "DOWNLOAD_HANDLERS": {}, "ROBOTSTXT_OBEY": False,
        "RETRY_ENABLED": False, "REDIRECT_ENABLED": False, "METAREFRESH_ENABLED": False,
        "TELNETCONSOLE_ENABLED": False, "COOKIES_ENABLED": False, "LOG_ENABLED": False,
    })
    process.crawl(_Replay)
    process.start(install_signal_handlers=False)
    if errors:
        raise errors[0]
    if len(results) != len(jobs):
        raise RuntimeError("Scrapy process stopped before all crawl jobs completed")
    return results
