from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from rq import get_current_job

from app.settings import settings
from app.llm_writer import generate_llm_sections, llm_is_configured


USER_AGENT = "WebsiteAuditBot/0.1 (+https://example.local)"

# Small, curated mappings (best-effort). This can be expanded over time or learned via LLM later.
KNOWN_WP_THEMES: dict[str, str] = {
    "hello-elementor": "Hello Elementor",
}
KNOWN_WP_PLUGINS: dict[str, str] = {
    "seo-by-rank-math-pro": "Rank Math SEO PRO (likely)",
    "seo-by-rank-math": "Rank Math SEO (likely)",
    "elementor": "Elementor",
    "elementor-pro": "Elementor Pro",
    "advanced-custom-fields": "Advanced Custom Fields (ACF)",
    "the-events-calendar": "The Events Calendar",
    "wp-rocket": "WP Rocket",
}


@dataclass(frozen=True)
class FetchResult:
    url: str
    status_code: int | None
    headers: dict[str, str]
    html: str | None
    error: str | None


def _same_host(a: str, b: str) -> bool:
    return urlparse(a).netloc.lower() == urlparse(b).netloc.lower()


def _normalize_url(u: str) -> str:
    parsed = urlparse(u)
    scheme = parsed.scheme or "https"
    netloc = parsed.netloc
    path = parsed.path or "/"
    return f"{scheme}://{netloc}{path}"


def fetch_html(url: str, timeout_s: float = 20.0) -> FetchResult:
    try:
        with httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"},
            follow_redirects=True,
            timeout=timeout_s,
            verify=settings.verify_ssl,
        ) as client:
            resp = client.get(url)
            ctype = resp.headers.get("content-type", "")
            if "text/html" not in ctype and "application/xhtml+xml" not in ctype:
                return FetchResult(
                    url=str(resp.url),
                    status_code=resp.status_code,
                    headers=dict(resp.headers),
                    html=None,
                    error=f"Unsupported content-type: {ctype}",
                )
            return FetchResult(
                url=str(resp.url),
                status_code=resp.status_code,
                headers=dict(resp.headers),
                html=resp.text,
                error=None,
            )
    except Exception as e:  # noqa: BLE001
        return FetchResult(url=url, status_code=None, headers={}, html=None, error=str(e))


def extract_links(base_url: str, html: str) -> list[str]:
    soup = BeautifulSoup(html, "lxml")
    links: list[str] = []
    for a in soup.select("a[href]"):
        href = a.get("href")
        if not href:
            continue
        href = href.strip()
        if href.startswith("#") or href.startswith("mailto:") or href.startswith("tel:"):
            continue
        abs_url = urljoin(base_url, href)
        parsed = urlparse(abs_url)
        if parsed.scheme not in ("http", "https"):
            continue
        abs_url = _normalize_url(abs_url)
        links.append(abs_url)
    # de-dup while preserving order
    seen: set[str] = set()
    out: list[str] = []
    for u in links:
        if u in seen:
            continue
        seen.add(u)
        out.append(u)
    return out


def extract_link_items(base_url: str, html: str) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    items: list[dict] = []
    for a in soup.select("a[href]"):
        href = a.get("href")
        if not href:
            continue
        href = href.strip()
        if href.startswith("#") or href.startswith("mailto:") or href.startswith("tel:"):
            continue
        abs_url = urljoin(base_url, href)
        parsed = urlparse(abs_url)
        if parsed.scheme not in ("http", "https"):
            continue
        abs_url = _normalize_url(abs_url)
        text = " ".join(a.get_text(" ", strip=True).split())
        items.append(
            {
                "url": abs_url,
                "text": text or None,
                "host": urlparse(abs_url).netloc.lower(),
            }
        )
    # de-dup by url but keep first text
    seen: set[str] = set()
    out: list[dict] = []
    for it in items:
        if it["url"] in seen:
            continue
        seen.add(it["url"])
        out.append(it)
    return out


def detect_wp_assets(base_url: str, html: str) -> dict:
    """
    Best-effort detection of WP themes/plugins from asset URLs like:
    /wp-content/themes/<theme>/...
    /wp-content/plugins/<plugin>/...
    """
    soup = BeautifulSoup(html, "lxml")
    asset_urls: list[str] = []
    for tag in soup.select("[src]"):
        v = tag.get("src")
        if v:
            asset_urls.append(urljoin(base_url, str(v)))
    for tag in soup.select('link[rel="stylesheet"][href]'):
        v = tag.get("href")
        if v:
            asset_urls.append(urljoin(base_url, str(v)))
    # include common meta URL locations (og:image, etc.)
    for tag in soup.select("meta[content]"):
        v = tag.get("content")
        if v and isinstance(v, str) and (v.startswith("/") or v.startswith("http")):
            asset_urls.append(urljoin(base_url, v))

    # fallback: scan raw html for wp-content references that may be inside CSS/JS
    for m in re.finditer(r"""(?P<p>(?:https?:)?//[^\s"'()<>]+/wp-content/(?:themes|plugins)/[^\s"'()<>]+)""", html):
        asset_urls.append(urljoin(base_url, m.group("p")))
    for m in re.finditer(r"""(?P<p>/wp-content/(?:themes|plugins)/[^\s"'()<>]+)""", html):
        asset_urls.append(urljoin(base_url, m.group("p")))

    # de-dup
    seen_asset: set[str] = set()
    dedup_assets: list[str] = []
    for u in asset_urls:
        su = str(u)
        if su in seen_asset:
            continue
        seen_asset.add(su)
        dedup_assets.append(su)
    asset_urls = dedup_assets

    themes: dict[str, dict] = {}
    plugins: dict[str, dict] = {}

    for raw in asset_urls:
        u = str(raw)
        if "/wp-content/themes/" in u:
            m = re.search(r"/wp-content/themes/([^/]+)/", u)
            if m:
                slug = m.group(1)
                themes.setdefault(slug, {"slug": slug, "version_hints": set(), "example_asset": u})
                qs = parse_qs(urlparse(u).query)
                ver = (qs.get("ver") or [None])[0]
                if ver:
                    themes[slug]["version_hints"].add(ver)
        if "/wp-content/plugins/" in u:
            m = re.search(r"/wp-content/plugins/([^/]+)/", u)
            if m:
                slug = m.group(1)
                plugins.setdefault(slug, {"slug": slug, "version_hints": set(), "example_asset": u})
                qs = parse_qs(urlparse(u).query)
                ver = (qs.get("ver") or [None])[0]
                if ver:
                    plugins[slug]["version_hints"].add(ver)

    def finalize(d: dict[str, dict]) -> list[dict]:
        out: list[dict] = []
        for slug, meta in sorted(d.items(), key=lambda kv: kv[0].lower()):
            out.append(
                {
                    "slug": slug,
                    "name_hint": (KNOWN_WP_THEMES.get(slug) if d is themes else KNOWN_WP_PLUGINS.get(slug)),
                    "version_hints": sorted(meta["version_hints"]),
                    "example_asset": meta["example_asset"],
                }
            )
        return out

    return {"themes": finalize(themes), "plugins": finalize(plugins)}


def detect_external_platforms(base_url: str, link_items: list[dict]) -> dict:
    base_host = urlparse(base_url).netloc.lower()
    external = [it for it in link_items if it.get("host") and it["host"] != base_host]

    def infer_purpose(text: str | None, url: str) -> str | None:
        blob = f"{text or ''} {url}".lower()
        rules = [
            ("membership", ["membership", "member", "join"]),
            ("login/auth", ["login", "log in", "signin", "sign in", "account", "portal"]),
            ("sponsorship", ["sponsor", "sponsorship"]),
            ("event registration", ["register", "registration", "ticket", "rsvp", "eventbrite", "lu.ma"]),
            ("payments/checkout", ["checkout", "stripe", "paypal"]),
            ("newsletter", ["newsletter", "subscribe", "mailchimp", "convertkit"]),
            ("forms", ["typeform", "google.com/forms", "form"]),
        ]
        for label, needles in rules:
            if any(n in blob for n in needles):
                return label
        return None

    grouped: dict[str, dict] = {}
    for it in external:
        host = it["host"]
        grouped.setdefault(host, {"host": host, "examples": [], "purposes": set()})
        grouped[host]["examples"].append({"url": it["url"], "text": it.get("text")})
        p = infer_purpose(it.get("text"), it["url"])
        if p:
            grouped[host]["purposes"].add(p)

    out = []
    for host, meta in sorted(grouped.items(), key=lambda kv: kv[0].lower()):
        out.append(
            {
                "host": host,
                "purposes": sorted(meta["purposes"]),
                "examples": meta["examples"][:8],
            }
        )
    return {"external_hosts": out}


def detect_event_registration_links(base_url: str, sitemap_analysis: dict) -> dict:
    """
    Best-effort:
    - pick a small sample of event URLs from sitemap analysis
    - fetch each event page
    - look for external links that smell like registration/RSVP/tickets
    """
    if not isinstance(sitemap_analysis, dict) or not sitemap_analysis.get("found"):
        return {"checked": 0, "events_checked": [], "external_registration_hosts": []}

    examples = (sitemap_analysis.get("examples") or {}).get("events") or []
    event_urls = [u for u in examples if "/event/" in urlparse(u).path.lower()][:5]
    if not event_urls:
        # fallback: sometimes only /events/ exists in examples
        event_urls = [u for u in examples if urlparse(u).path.lower().strip("/").startswith("event")][:5]

    base_host = urlparse(base_url).netloc.lower()
    host_hits: dict[str, dict] = {}
    checked = 0

    registration_hosts_hint = {
        "eventbrite.com",
        "www.eventbrite.com",
        "lu.ma",
        "www.meetup.com",
        "meetup.com",
        "zoom.us",
        "teams.microsoft.com",
        "gotowebinar.com",
        "www.gotowebinar.com",
        "evnt.is",  # common shortlink used by some event tooling
    }

    for ev_url in event_urls:
        fr = fetch_html(ev_url, timeout_s=25.0)
        checked += 1
        if fr.error or not fr.html:
            continue
        # Scan both structured links and raw HTML for embedded shortlinks/widgets.
        items = extract_link_items(fr.url, fr.html)
        raw_urls = set(re.findall(r"https?://[^\s'\"<>]+", fr.html))

        candidates: list[tuple[str, str | None]] = []
        for it in items:
            candidates.append((it["url"], it.get("text")))
        for u in raw_urls:
            candidates.append((u, None))

        for url, text in candidates:
            host = urlparse(url).netloc.lower()
            if not host or host == base_host:
                continue
            blob = f"{(text or '')} {url}".lower()
            is_registration = (
                host in registration_hosts_hint
                or any(x in blob for x in ["register", "registration", "ticket", "rsvp", "buy", "checkout"])
            )
            if not is_registration:
                continue

            host_hits.setdefault(host, {"host": host, "examples": [], "event_pages": set()})
            host_hits[host]["examples"].append({"url": url, "text": text})
            host_hits[host]["event_pages"].add(fr.url)

    external_hosts = []
    for host, meta in sorted(host_hits.items(), key=lambda kv: kv[0].lower()):
        external_hosts.append(
            {
                "host": host,
                "purpose": "event registration",
                "event_pages": sorted(list(meta["event_pages"]))[:5],
                "examples": meta["examples"][:8],
            }
        )

    return {
        "checked": checked,
        "events_checked": event_urls,
        "external_registration_hosts": external_hosts,
    }


def capture_screenshots(job_id: str, base_url: str, page_urls: list[str]) -> dict:
    """
    Capture desktop + mobile screenshots for a small set of pages.
    Saves to app/static/reports/<job_id>/...
    Returns { 'saved': [...], 'errors': [...] }
    """
    saved: list[dict] = []
    errors: list[dict] = []
    ux_checks: list[dict] = []

    out_dir = Path(__file__).parent / "static" / "reports" / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    # Backward-compatible input: allow list[str] or list[dict{url,label}]
    page_items: list[dict] = []
    for it in page_urls:
        if isinstance(it, str):
            page_items.append({"url": it, "label": None})
        elif isinstance(it, dict) and it.get("url"):
            page_items.append({"url": str(it["url"]), "label": it.get("label")})

    # cap pages (hybrid mode selects fewer, higher-signal pages)
    urls: list[dict] = []
    seen = set()
    for it in page_items:
        u = it.get("url")
        if not u or u in seen:
            continue
        seen.add(u)
        urls.append(it)
        if len(urls) >= 6:
            break

    viewports = [
        ("desktop", {"width": 1366, "height": 768}),
        ("mobile", {"width": 390, "height": 844}),
    ]

    try:
        from playwright.sync_api import sync_playwright  # lazy import
    except Exception as e:  # noqa: BLE001
        return {"saved": [], "errors": [{"error": f"playwright import failed: {e}"}]}

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(args=["--no-sandbox"])
            try:
                for idx, it in enumerate(urls):
                    url = it["url"]
                    page_label = it.get("label") or ("homepage" if idx == 0 else f"page-{idx}")
                    for vp_name, vp in viewports:
                        try:
                            ctx = browser.new_context(
                                viewport=vp,
                                device_scale_factor=1,
                                ignore_https_errors=not settings.verify_ssl,
                            )
                            page = ctx.new_page()
                            page.goto(url, wait_until="networkidle", timeout=45000)
                            page.wait_for_timeout(500)

                            # Lightweight UX checks (A + D hybrid)
                            try:
                                ux = page.evaluate(
                                    """() => {
  const doc = document.documentElement;
  const body = document.body;
  const cw = doc.clientWidth || window.innerWidth;
  const sw = Math.max(doc.scrollWidth || 0, body?.scrollWidth || 0);
  const hasHorizontalScroll = sw > cw + 2;

  const candidates = Array.from(document.querySelectorAll('a,button,[role=\"button\"],[type=\"button\"],[type=\"submit\"]'))
    .filter(el => {
      const txt = (el.innerText || '').trim().toLowerCase();
      return txt.length > 0;
    });
  const ctaKeywords = ['join','membership','sign up','signup','register','rsvp','contact','get started','start'];
  const viewportH = window.innerHeight || 800;
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 40 || r.height < 20) return false;
    if (r.bottom <= 0 || r.right <= 0) return false;
    if (r.top >= viewportH || r.left >= cw) return false;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity || '1') === 0) return false;
    return true;
  };
  const ctas = candidates.filter(el => {
    const txt = (el.innerText || '').trim().toLowerCase();
    return ctaKeywords.some(k => txt.includes(k));
  });
  const hasAboveFoldCTA = ctas.some(el => {
    if (!visible(el)) return false;
    const r = el.getBoundingClientRect();
    return r.top >= 0 && r.bottom <= viewportH;
  });

  const allEls = Array.from(document.querySelectorAll('body *'));
  let offscreen = 0;
  for (const el of allEls) {
    const r = el.getBoundingClientRect();
    if (r.width < 200 || r.height < 20) continue;
    if (r.left < -5 || r.right > cw + 5) { offscreen++; }
    if (offscreen >= 25) break;
  }

  return {
    clientWidth: cw,
    scrollWidth: sw,
    hasHorizontalScroll,
    offscreenElementsEstimate: offscreen,
    hasAboveFoldCTA
  };
}"""
                                )
                                if isinstance(ux, dict):
                                    ux_checks.append(
                                        {
                                            "page_url": url,
                                            "page_label": page_label,
                                            "viewport": vp_name,
                                            **ux,
                                        }
                                    )
                            except Exception:
                                pass

                            filename = f"{page_label}_{vp_name}.png"
                            path = out_dir / filename
                            page.screenshot(path=str(path), full_page=True)
                            ctx.close()

                            public_url = f"/static/reports/{job_id}/{filename}"
                            saved.append(
                                {
                                    "page_url": url,
                                    "page_label": page_label,
                                    "viewport": vp_name,
                                    "file": filename,
                                    "public_url": public_url,
                                }
                            )
                        except Exception as e:  # noqa: BLE001
                            errors.append({"page_url": url, "viewport": vp_name, "error": str(e)})
            finally:
                browser.close()
    except Exception as e:  # noqa: BLE001
        errors.append({"error": str(e)})

    return {"saved": saved, "errors": errors, "ux_checks": ux_checks}


def _format_opportunity(o: dict) -> str:
    title = o.get("title") or o.get("id") or "Opportunity"
    dv = o.get("displayValue")
    if dv:
        return f"{title} — {dv}"
    nv = o.get("numericValue")
    unit = o.get("numericUnit")
    if nv is not None and unit:
        return f"{title} — {nv} {unit}"
    return str(title)


def _opps_by_id(strat: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for o in (strat.get("top_opportunities") or []):
        if isinstance(o, dict) and o.get("id"):
            out[o["id"]] = o
    return out


def attach_screenshot_urls_to_ux_checks(ux_checks: list[dict], screenshots: list[dict]) -> list[dict]:
    """
    Adds screenshot_public_url to each ux_check when a matching screenshot exists.
    Match priority: (page_label, viewport) then (page_url, viewport).
    """
    by_label_viewport: dict[tuple[str, str], str] = {}
    by_url_viewport: dict[tuple[str, str], str] = {}

    for s in screenshots or []:
        if not isinstance(s, dict):
            continue
        pu = s.get("public_url")
        vp = s.get("viewport")
        lbl = s.get("page_label")
        u = s.get("page_url")
        if pu and vp and lbl:
            by_label_viewport[(str(lbl), str(vp))] = str(pu)
        if pu and vp and u:
            by_url_viewport[(str(u), str(vp))] = str(pu)

    out: list[dict] = []
    for x in ux_checks or []:
        if not isinstance(x, dict):
            continue
        lbl = x.get("page_label")
        vp = x.get("viewport")
        u = x.get("page_url")
        pu = None
        if lbl and vp:
            pu = by_label_viewport.get((str(lbl), str(vp)))
        if pu is None and u and vp:
            pu = by_url_viewport.get((str(u), str(vp)))
        y = dict(x)
        if pu:
            y["screenshot_public_url"] = pu
        out.append(y)
    return out


def compute_overall_score(result: dict) -> int:
    """
    Simple, explainable scoring:
    - Base = performance score (mobile preferred, else desktop), else 65
    - Penalties for UX issues (horizontal overflow, missing mobile CTA)
    """
    base = 65
    ps = result.get("pagespeed_summary") or {}
    if isinstance(ps, dict):
        mob = ps.get("mobile") or {}
        desk = ps.get("desktop") or {}
        strat = mob if isinstance(mob, dict) and mob else (desk if isinstance(desk, dict) else {})
        try:
            perf = (strat.get("scores") or {}).get("performance")
            if isinstance(perf, int):
                base = perf
        except Exception:
            pass

    ux = result.get("ux_checks") or []
    horiz = sum(1 for x in ux if isinstance(x, dict) and x.get("hasHorizontalScroll"))
    nocta = sum(1 for x in ux if isinstance(x, dict) and x.get("viewport") == "mobile" and not x.get("hasAboveFoldCTA"))

    score = base
    score -= min(15, horiz * 3)
    score -= min(12, nocta * 2)
    return max(0, min(100, int(round(score))))


def build_executive_summary(result: dict) -> dict:
    score = compute_overall_score(result)
    recs = result.get("recommendations") or []
    top = [r for r in recs if isinstance(r, dict) and r.get("priority") in ("P0", "P1", "P2")][:5]
    key_findings = []
    for r in top[:4]:
        key_findings.append(f"{r.get('priority')} — {r.get('title')}")
    if not key_findings:
        key_findings = ["No major issues detected from current signals."]

    next_7 = []
    for r in top[:3]:
        next_7.append(f"{r.get('title')}: {r.get('how_to_fix')}")
    if not next_7:
        next_7 = ["Review performance/UX manually for high-traffic pages and prioritize fixes."]

    return {
        "overall_score": score,
        "key_findings": key_findings,
        "next_7_days_plan": next_7,
    }


def build_section_intros(result: dict) -> dict:
    """
    Deterministic fallback intros (LLM can override via llm_sections.section_intros).
    """
    url = ((result.get("site") or {}).get("url")) if isinstance(result, dict) else None
    return {
        "Executive Summary": "This section summarizes the overall health of the website and highlights the highest-impact issues to prioritize first.",
        "Ideal Overview": f"This section describes the ideal purpose and objectives of the website ({url or 'the target site'}), clarifying what outcomes the site should optimize for.",
        "Website Overview": "This section provides a concise, client-ready description of what the website does and the core journeys it supports.",
        "Technology Stack": "This section documents the detected platform, themes, and plugins to help scope changes and identify performance/SEO risks tied to the implementation.",
        "Content Structure": "This section summarizes site structure (pages/posts/events) to understand content scale, navigation, and how easily users and search engines can discover key pages.",
        "SEO & Indexing": "This section reviews foundational SEO signals (titles, meta, canonical, robots, sitemap) and identifies practical improvements that can increase visibility and CTR.",
        "Membership/Login": "This section identifies authentication/membership flows and whether third-party platforms introduce friction or tracking gaps.",
        "Event Registration": "This section identifies event registration flows and external redirects that may impact conversion, analytics attribution, and user experience.",
        "Performance": "This section reports real PageSpeed/Lighthouse scores and opportunities, converting them into prioritized actions that improve Core Web Vitals.",
        "UX Checks": "This section reports automated UX signals from real rendering (Playwright), such as layout overflow and CTA visibility, to surface issues users actually experience.",
        "Screenshots": "This section provides visual evidence (desktop and mobile) for key pages and affected pages, supporting UX findings and stakeholder alignment.",
        "Recommendations": "This section consolidates prioritized fixes with business impact and evidence, forming a practical action plan.",
        "Front-end Audit": "This section adds consultant-style UX recommendations that translate signals into implementation guidance and conversion impact.",
        "SEO Enhancements": "This section provides contextual SEO actions tied to the site’s structure and indexing signals (not generic advice).",
        "Performance Suggestions": "This section provides concrete performance improvements tied to measured bottlenecks (JS/CSS/images/render-blocking).",
        "Assumptions": "This section lists any explicit assumptions where direct evidence is missing, to keep the audit trustworthy.",
        "Closing Summary": "This section closes the report with a clear takeaway and recommended next steps for execution.",
    }


def build_rule_based_seo_recommendations(result: dict) -> list[str]:
    seo = result.get("seo_home") or {}
    common = result.get("common_files") or {}
    sitemap = result.get("sitemap_analysis") or {}

    out: list[str] = []

    title = seo.get("title")
    desc = seo.get("meta_description")
    robots_meta = seo.get("robots_meta")
    canonical = seo.get("canonical")

    if not title:
        out.append("Homepage title tag was not observed; add a clear, keyword-aligned title to improve rankings and CTR.")
    if isinstance(title, str) and len(title) > 65:
        out.append("Homepage title appears long; shorten to ~50–60 characters to avoid truncation in search results.")

    if not desc:
        out.append("Homepage meta description is missing; add a concise value-driven description to improve SERP CTR.")
    elif isinstance(desc, str) and len(desc) < 80:
        out.append("Homepage meta description is very short; expand to ~140–160 characters to better communicate value and improve CTR.")

    if robots_meta and "noindex" in str(robots_meta).lower():
        out.append("Robots meta indicates noindex; confirm this is intentional or it may block search visibility.")

    if not canonical:
        out.append("Canonical URL was not observed; set canonical to prevent duplicate indexing and consolidate ranking signals.")

    robots_status = ((common.get("robots_txt") or {}).get("status_code"))
    if robots_status != 200:
        out.append("robots.txt is missing or non-200; add a robots.txt that references the sitemap and avoids accidental crawl blocking.")

    if isinstance(sitemap, dict) and sitemap.get("found"):
        counts = sitemap.get("counts") or {}
        if (counts.get("events") or 0) > 0:
            out.append("Events exist at scale; ensure Event schema and consistent indexable event detail pages to capture event-related search demand.")
        if (counts.get("posts") or 0) > 0:
            out.append("Content/posts exist; ensure category/tag archives are curated (or noindexed) to avoid thin/duplicate pages.")
    else:
        out.append("Sitemap was not confirmed; ensure an XML sitemap is generated and submitted in Google Search Console.")

    # WooCommerce-specific guidance when detected
    wp_assets = result.get("wp_assets") or {}
    plugins = (wp_assets.get("plugins") or []) if isinstance(wp_assets, dict) else []
    plugin_slugs = {str(p.get("slug")).lower() for p in plugins if isinstance(p, dict) and p.get("slug")}
    is_woo = "woocommerce" in plugin_slugs or "variation-swatches-woo" in plugin_slugs
    if is_woo:
        out.append("For WooCommerce category pages (`/product-category/...`), add unique SEO titles/descriptions + short intro copy and internal links to top categories to avoid thin template pages.")
        out.append("Prevent index bloat from filter/sort parameter URLs (canonical + selective noindex for faceted navigation) so Google focuses on core category and product pages.")
        out.append("Add/validate structured data (Product/Offer, Breadcrumb) on product and category pages to improve rich-result eligibility and CTR.")
        out.append("Ensure product imagery has descriptive alt text (style/occasion/fit) to improve accessibility and image search traffic.")

    # Practical verification loop
    out.append("Use Google Search Console to monitor Coverage + Core Web Vitals after fixes (confirm indexing stability and whether rankings/CTR improve on key category queries).")
    return out


def _should_include_sampled_url(u: str) -> bool:
    ul = u.lower()
    if "/cdn-cgi/" in ul:
        return False
    if "email-protection" in ul:
        return False
    if "/wp-json" in ul:
        return False
    return True


def sanitize_llm_sections(result: dict) -> None:
    """
    Guardrails: ensure LLM sections don't contradict deterministic evidence.
    Mutates result in-place.
    """
    llm = result.get("llm_sections")
    if not isinstance(llm, dict):
        return

    ux = result.get("ux_checks") or []
    has_h_overflow = any(isinstance(x, dict) and x.get("hasHorizontalScroll") for x in ux)

    fea = llm.get("front_end_audit")
    if isinstance(fea, list):
        cleaned: list[dict] = []
        for it in fea:
            if not isinstance(it, dict):
                continue
            issue = str(it.get("issue") or "").lower()
            # If we did not detect overflow, disallow overflow claims
            if (("horizontal overflow" in issue) or ("horizontal scroll" in issue)) and not has_h_overflow:
                continue
            cleaned.append(it)
        llm["front_end_audit"] = cleaned

    # Deduplicate seo_recommendations if they repeat rule-based items
    seo_llm = llm.get("seo_recommendations")
    seo_rb = result.get("seo_recommendations_rule_based") or []
    if isinstance(seo_llm, list) and isinstance(seo_rb, list):
        rb_norm = {str(x).strip().lower() for x in seo_rb if isinstance(x, str)}
        llm["seo_recommendations"] = [x for x in seo_llm if not isinstance(x, str) or x.strip().lower() not in rb_norm]


def select_screenshot_pages(
    home_url: str,
    base_url: str,
    link_items: list[dict],
    sitemap_analysis: dict,
) -> list[dict]:
    """
    A + D hybrid:
    - Always include homepage
    - Prefer key pages if present (about/contact/membership/sponsorship/initiatives/insights/events)
    - Add "affected" pages based on sitemap existence (e.g. one event detail, one post detail)
    Returns list of {url,label}
    """
    base_host = urlparse(base_url).netloc.lower()
    internal = [it for it in link_items if (it.get("host") or "").lower() == base_host]

    def pick_by_path_keywords(label: str, keywords: list[str]) -> dict | None:
        for it in internal:
            p = urlparse(it["url"]).path.lower()
            if any(k in p for k in keywords):
                return {"url": it["url"], "label": label}
        return None

    chosen: list[dict] = [{"url": home_url, "label": "homepage"}]

    key_specs = [
        ("about", ["about"]),
        ("contact", ["contact"]),
        ("membership", ["membership", "join"]),
        ("sponsorship", ["sponsor"]),
        ("initiatives", ["initiative", "initiatives"]),
        ("insights", ["insight", "blog", "news"]),
        ("events", ["events"]),
    ]
    for label, kws in key_specs:
        it = pick_by_path_keywords(label, kws)
        if it:
            chosen.append(it)

    # D: add high-signal content detail pages if the site has them
    if isinstance(sitemap_analysis, dict) and sitemap_analysis.get("found"):
        ex = sitemap_analysis.get("examples") or {}
        # add one event detail if available
        evs = ex.get("events") or []
        ev_detail = next((u for u in evs if "/event/" in urlparse(u).path.lower()), None)
        if ev_detail:
            chosen.append({"url": ev_detail, "label": "event-detail"})
        # add one post-ish detail page if available
        posts = ex.get("posts") or []
        post_detail = next((u for u in posts if urlparse(u).path and urlparse(u).path not in ("/", "/insights/")), None)
        if post_detail:
            chosen.append({"url": post_detail, "label": "post-detail"})

    # de-dup preserve order
    out: list[dict] = []
    seen = set()
    for it in chosen:
        u = it.get("url")
        if not u or u in seen:
            continue
        seen.add(u)
        out.append(it)
    return out


def detect_wordpress(html: str) -> dict:
    soup = BeautifulSoup(html, "lxml")
    generator = soup.find("meta", attrs={"name": "generator"})
    generator_content = (generator.get("content") if generator else "") or ""
    has_wp_paths = "wp-content" in html or "wp-includes" in html
    wp_json_hint = bool(re.search(r"https?://[^\"']+/wp-json/?", html))

    wp_version = None
    m = re.search(r"WordPress\s+([0-9.]+)", generator_content, re.I)
    if m:
        wp_version = m.group(1)

    return {
        "is_wordpress_likely": bool(has_wp_paths or wp_json_hint or "wordpress" in generator_content.lower()),
        "wp_version_hint": wp_version,
        "generator_tag": generator_content or None,
    }


def detect_seo_basics(base_url: str, html: str) -> dict:
    soup = BeautifulSoup(html, "lxml")
    title = (soup.title.string.strip() if soup.title and soup.title.string else None)

    def meta(name: str) -> str | None:
        tag = soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            return str(tag.get("content")).strip()
        return None

    def prop(property_name: str) -> str | None:
        tag = soup.find("meta", attrs={"property": property_name})
        if tag and tag.get("content"):
            return str(tag.get("content")).strip()
        return None

    canonical = None
    canon = soup.find("link", attrs={"rel": lambda v: v and "canonical" in v})
    if canon and canon.get("href"):
        canonical = urljoin(base_url, canon.get("href"))

    h1_count = len(soup.select("h1"))

    return {
        "title": title,
        "meta_description": meta("description"),
        "robots_meta": meta("robots"),
        "canonical": canonical,
        "open_graph": {
            "og:title": prop("og:title"),
            "og:description": prop("og:description"),
            "og:image": prop("og:image"),
            "og:url": prop("og:url"),
        },
        "h1_count": h1_count,
    }


def check_common_files(base_url: str) -> dict:
    robots_url = urljoin(base_url, "/robots.txt")
    sitemap_candidates = [
        urljoin(base_url, "/sitemap.xml"),
        urljoin(base_url, "/sitemap_index.xml"),
        urljoin(base_url, "/sitemap-index.xml"),
    ]
    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
        timeout=15.0,
        verify=settings.verify_ssl,
    ) as client:
        robots = client.get(robots_url)
        sitemaps = []
        for s in sitemap_candidates:
            r = client.get(s)
            sitemaps.append({"url": str(r.url), "status_code": r.status_code})
    return {
        "robots_txt": {"url": str(robots.url), "status_code": robots.status_code},
        "sitemap_candidates": sitemaps,
    }


def _fetch_text(url: str, timeout_s: float = 30.0) -> tuple[int | None, str | None, str | None]:
    try:
        with httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept": "text/xml,application/xml,text/plain,*/*"},
            follow_redirects=True,
            timeout=timeout_s,
            verify=settings.verify_ssl,
        ) as client:
            r = client.get(url)
            return r.status_code, r.text, None
    except Exception as e:  # noqa: BLE001
        return None, None, str(e)


def _xml_locs(xml_text: str) -> tuple[str, list[str]]:
    """
    Returns (kind, locs) where kind is 'index', 'urlset', or 'unknown'.
    """
    try:
        root = ET.fromstring(xml_text.strip().encode("utf-8", errors="ignore"))
    except Exception:  # noqa: BLE001
        return "unknown", []

    tag = root.tag.lower()
    if tag.endswith("sitemapindex"):
        locs = []
        for loc in root.findall(".//{*}sitemap/{*}loc"):
            if loc.text:
                locs.append(loc.text.strip())
        return "index", locs
    if tag.endswith("urlset"):
        locs = []
        for loc in root.findall(".//{*}url/{*}loc"):
            if loc.text:
                locs.append(loc.text.strip())
        return "urlset", locs
    return "unknown", []


def _infer_bucket_from_sitemap_url(sitemap_url: str) -> str | None:
    u = sitemap_url.lower()
    if "post-sitemap" in u:
        return "posts"
    if "page-sitemap" in u:
        return "pages"
    if "tribe_events-sitemap" in u or "event-sitemap" in u:
        return "events"
    if "initiative-sitemap" in u:
        return "initiatives"
    if any(x in u for x in ["category-sitemap", "tag-sitemap", "author-sitemap"]):
        return "archives"
    return None


def _classify_url_fallback(url: str) -> str:
    path = urlparse(url).path.lower().strip("/")
    if not path:
        return "pages"
    if path.startswith(("tag/", "category/", "author/", "page/")):
        return "archives"
    if path.startswith("events") or "/events/" in path:
        return "events"
    if path.startswith("initiatives") or "/initiative" in path:
        return "initiatives"
    if path.startswith("insights") or path.startswith("blog") or "/blog/" in path:
        return "posts"
    return "pages"


def analyze_sitemaps(base_url: str, common_files: dict, max_child_sitemaps: int = 12, max_urls: int = 3000) -> dict:
    candidates = common_files.get("sitemap_candidates") or []
    live = [c for c in candidates if (c or {}).get("status_code") == 200 and (c or {}).get("url")]
    if not live:
        return {"found": False, "reason": "No sitemap candidate returned 200"}

    # Prefer sitemap index if present
    chosen = None
    for c in live:
        if "sitemap_index" in c["url"] or "sitemap-index" in c["url"]:
            chosen = c["url"]
            break
    if not chosen:
        chosen = live[0]["url"]

    code, text, err = _fetch_text(chosen)
    if err or not text or code != 200:
        return {"found": False, "reason": f"Failed to fetch sitemap: {err or code}", "sitemap_url": chosen}

    kind, locs = _xml_locs(text)
    child_sitemaps: list[str] = []
    typed_urls: list[tuple[str, str]] = []  # (bucket, url)
    if kind == "index":
        child_sitemaps = locs[:max_child_sitemaps]
        for sm in child_sitemaps:
            sc, st, se = _fetch_text(sm)
            if se or not st or sc != 200:
                continue
            _, u = _xml_locs(st)
            bucket_hint = _infer_bucket_from_sitemap_url(sm)
            for one in u:
                typed_urls.append((bucket_hint or "unknown", one))
                if len(typed_urls) >= max_urls:
                    break
            if len(typed_urls) >= max_urls:
                break
    elif kind == "urlset":
        typed_urls = [("unknown", u) for u in locs[:max_urls]]
    else:
        return {"found": False, "reason": "Unrecognized sitemap XML", "sitemap_url": chosen}

    base_host = urlparse(base_url).netloc.lower()
    # keep only same host
    typed_urls = [(b, u) for (b, u) in typed_urls if urlparse(u).netloc.lower() == base_host]

    buckets: dict[str, list[str]] = {"pages": [], "posts": [], "events": [], "initiatives": [], "archives": [], "other": []}
    for b, u in typed_urls:
        final_bucket = b
        if final_bucket in (None, "unknown"):
            final_bucket = _classify_url_fallback(u)
        if final_bucket not in buckets:
            final_bucket = "other"
        buckets[final_bucket].append(u)

    return {
        "found": True,
        "sitemap_url": chosen,
        "kind": kind,
        "child_sitemaps": child_sitemaps,
        "total_urls_sampled": len(typed_urls),
        "counts": {k: len(v) for k, v in buckets.items()},
        "examples": {k: v[:10] for k, v in buckets.items() if v},
    }


def pagespeed_insights(url: str) -> dict | None:
    """
    Non-fatal metrics collection.
    If PSI fails/timeouts, return an object with error info rather than crashing the audit.
    """
    if not settings.google_psi_api_key:
        return None
    endpoint = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
    out: dict = {"mobile": None, "desktop": None, "errors": []}
    try:
        with httpx.Client(timeout=60.0, verify=settings.verify_ssl) as client:
            for strategy in ("mobile", "desktop"):
                try:
                    resp = client.get(
                        endpoint,
                        params={
                            "url": url,
                            "strategy": strategy,
                            "category": ["performance", "seo", "accessibility", "best-practices"],
                            "key": settings.google_psi_api_key,
                        },
                    )
                    resp.raise_for_status()
                    out[strategy] = resp.json()
                except Exception as e:  # noqa: BLE001
                    out["errors"].append({"strategy": strategy, "error": str(e)})
    except Exception as e:  # noqa: BLE001
        out["errors"].append({"strategy": "client", "error": str(e)})
    # If both strategies failed, treat as "not collected"
    if out.get("mobile") is None and out.get("desktop") is None:
        return None
    return out


def summarize_pagespeed(psi: dict | None) -> dict | None:
    """
    Extract a small, client-friendly summary from PSI JSON.
    Returns None if psi is None.
    """
    if not psi:
        return None

    def pick_strategy(strategy: str) -> dict | None:
        blob = psi.get(strategy)
        if not isinstance(blob, dict):
            return None
        lr = blob.get("lighthouseResult") or {}
        if not isinstance(lr, dict):
            return None

        cats = lr.get("categories") or {}
        audits = lr.get("audits") or {}

        def score(name: str) -> int | None:
            try:
                s = (((cats.get(name) or {}).get("score")))
                if s is None:
                    return None
                return int(round(float(s) * 100))
            except Exception:  # noqa: BLE001
                return None

        def audit_metric(audit_id: str) -> dict | None:
            a = audits.get(audit_id) or {}
            if not isinstance(a, dict):
                return None
            out = {}
            if "displayValue" in a:
                out["display"] = a.get("displayValue")
            if "numericValue" in a:
                out["numericValue"] = a.get("numericValue")
            if "unit" in a:
                out["unit"] = a.get("unit")
            return out or None

        def opportunities(limit: int = 8) -> list[dict]:
            opps: list[dict] = []
            for audit_id, a in (audits or {}).items():
                if not isinstance(a, dict):
                    continue
                details = a.get("details") or {}
                if not isinstance(details, dict):
                    continue
                if details.get("type") != "opportunity":
                    continue
                # numericValue is usually "estimatedSavingsMs"
                nv = a.get("numericValue")
                if nv is None:
                    continue
                opps.append(
                    {
                        "id": audit_id,
                        "title": a.get("title"),
                        "description": a.get("description"),
                        "displayValue": a.get("displayValue"),
                        "numericValue": nv,
                        "numericUnit": a.get("numericUnit"),
                        "score": a.get("score"),
                    }
                )
            # Sort by highest savings first (when numericUnit is ms)
            opps.sort(key=lambda x: float(x.get("numericValue") or 0), reverse=True)
            return opps[:limit]

        def diagnostics(ids: list[str]) -> dict:
            out = {}
            for audit_id in ids:
                a = audits.get(audit_id) or {}
                if not isinstance(a, dict):
                    continue
                out[audit_id] = {
                    "title": a.get("title"),
                    "displayValue": a.get("displayValue"),
                    "score": a.get("score"),
                }
            return out

        return {
            "scores": {
                "performance": score("performance"),
                "seo": score("seo"),
                "accessibility": score("accessibility"),
                "best_practices": score("best-practices"),
            },
            "metrics": {
                "fcp": audit_metric("first-contentful-paint"),
                "lcp": audit_metric("largest-contentful-paint"),
                "cls": audit_metric("cumulative-layout-shift"),
                "inp": audit_metric("interaction-to-next-paint"),
                "tbt": audit_metric("total-blocking-time"),
                "speed_index": audit_metric("speed-index"),
            },
            "top_opportunities": opportunities(),
            "diagnostics": diagnostics(
                [
                    "render-blocking-resources",
                    "unused-javascript",
                    "unused-css-rules",
                    "modern-image-formats",
                    "uses-responsive-images",
                    "uses-optimized-images",
                    "uses-text-compression",
                    "efficient-animated-content",
                    "unminified-javascript",
                    "unminified-css",
                    "uses-rel-preconnect",
                    "uses-rel-preload",
                    "font-display",
                ]
            ),
            "final_url": lr.get("finalUrl"),
        }

    return {
        "mobile": pick_strategy("mobile"),
        "desktop": pick_strategy("desktop"),
        "errors": psi.get("errors") if isinstance(psi, dict) else None,
    }


def summarize_recommendations(findings: dict) -> list[dict]:
    recs: list[dict] = []

    seo = findings.get("seo_home", {})
    if not seo.get("meta_description"):
        recs.append(
            {
                "priority": "P1",
                "title": "Add meta description on homepage",
                "why_it_matters": "Improves click-through rate and search snippet quality.",
                "how_to_fix": "Add a concise meta description (~150–160 chars) that matches search intent.",
            }
        )
    if (seo.get("h1_count") or 0) != 1:
        recs.append(
            {
                "priority": "P2",
                "title": "Normalize H1 usage",
                "why_it_matters": "A single clear H1 helps page structure and accessibility.",
                "how_to_fix": "Ensure exactly one primary H1 per page; use H2/H3 for sections.",
            }
        )

    common = findings.get("common_files", {})
    if common.get("robots_txt", {}).get("status_code") != 200:
        recs.append(
            {
                "priority": "P1",
                "title": "Add/verify robots.txt",
                "why_it_matters": "Helps control crawling and points to sitemap.",
                "how_to_fix": "Create `/robots.txt` and include `Sitemap: <url>` line.",
            }
        )
    sitemap_candidates = common.get("sitemap_candidates") or []
    has_any_sitemap = any((c or {}).get("status_code") == 200 for c in sitemap_candidates)
    if not has_any_sitemap:
        recs.append(
            {
                "priority": "P1",
                "title": "Create and publish sitemap.xml (or sitemap_index.xml)",
                "why_it_matters": "Improves discovery and indexing of pages.",
                "how_to_fix": "Generate via CMS/SEO plugin and submit in Google Search Console.",
            }
        )

    if findings.get("pagespeed") is None:
        recs.append(
            {
                "priority": "P2",
                "title": "Run performance audit (PageSpeed/Lighthouse)",
                "why_it_matters": "Performance impacts UX and rankings (Core Web Vitals).",
                "how_to_fix": "Enable PageSpeed Insights API key in this tool, or run Lighthouse locally.",
            }
        )
    else:
        ps = (findings.get("pagespeed_summary") or {}) if isinstance(findings.get("pagespeed_summary"), dict) else {}
        mob = (ps.get("mobile") or {}) if isinstance(ps, dict) else {}
        desk = (ps.get("desktop") or {}) if isinstance(ps, dict) else {}
        # Use mobile first, fallback to desktop if mobile is missing
        strat = mob if isinstance(mob, dict) and mob else (desk if isinstance(desk, dict) else {})

        opps = (strat.get("top_opportunities") or []) if isinstance(strat, dict) else []
        opp_ids = {o.get("id") for o in opps if isinstance(o, dict) and o.get("id")}
        opp_map = _opps_by_id(strat) if isinstance(strat, dict) else {}
        scores = (strat.get("scores") or {}) if isinstance(strat, dict) else {}
        perf = scores.get("performance")

        if isinstance(perf, int) and perf < 70:
            priority = "P1" if perf < 60 else "P2"
            recs.append(
                {
                    "priority": priority,
                    "title": f"Improve performance score (<{70 if priority == 'P2' else 60})",
                    "why_it_matters": "Performance impacts conversions and Core Web Vitals (SEO + UX).",
                    "how_to_fix": "Prioritize LCP optimization, reduce JS/CSS bloat, and ensure caching/CDN is configured correctly.",
                    "business_impact": "Faster pages reduce bounce and increase conversions (signups/leads), especially on mobile networks.",
                }
            )
        cls = (((strat.get("metrics") or {}).get("cls") or {}).get("numericValue")) if isinstance(strat, dict) else None
        if isinstance(cls, (int, float)) and cls > 0.1:
            recs.append(
                {
                    "priority": "P1",
                    "title": "Reduce layout shift (CLS > 0.1)",
                    "why_it_matters": "High CLS causes mis-clicks and poor perceived quality; it’s a Core Web Vital.",
                    "how_to_fix": "Set explicit image/video dimensions, reserve space for embeds, and avoid late-loading UI injections above the fold.",
                    "business_impact": "Reducing mis-clicks improves form completions and prevents user frustration during key actions.",
                }
            )
        lcp = (((strat.get("metrics") or {}).get("lcp") or {}).get("numericValue")) if isinstance(strat, dict) else None
        if isinstance(lcp, (int, float)) and lcp > 2500:
            recs.append(
                {
                    "priority": "P1",
                    "title": "Improve Largest Contentful Paint (LCP > 2.5s)",
                    "why_it_matters": "LCP is a Core Web Vital; slow LCP hurts SEO and first impression.",
                    "how_to_fix": "Optimize hero media, pre-load critical resources, and reduce render-blocking CSS/JS.",
                    "business_impact": "Improving first-impression load speed increases trust and engagement, improving lead/member conversion.",
                }
            )

        # Opportunity-driven, specific recs (mobile-first, desktop fallback)
        if "render-blocking-resources" in opp_ids:
            recs.append(
                {
                    "priority": "P1",
                    "title": "Eliminate render-blocking resources",
                    "why_it_matters": "Render-blocking CSS/JS delays first paint and worsens LCP on mobile.",
                    "how_to_fix": "Inline critical CSS, defer non-critical JS, and load below-the-fold CSS asynchronously.",
                    "evidence": {"source": "pagespeed", "opportunity_id": "render-blocking-resources", "summary": _format_opportunity(opp_map.get("render-blocking-resources", {}))},
                    "business_impact": "Users see content sooner, reducing abandonment on mobile and improving conversion to membership/signup flows.",
                }
            )
        if "unused-javascript" in opp_ids:
            recs.append(
                {
                    "priority": "P1",
                    "title": "Reduce unused JavaScript",
                    "why_it_matters": "Unused JS increases parse/execute time and hurts interactivity on mobile.",
                    "how_to_fix": "Remove unused plugins/widgets, code-split, and load scripts only on pages that need them.",
                    "evidence": {"source": "pagespeed", "opportunity_id": "unused-javascript", "summary": _format_opportunity(opp_map.get("unused-javascript", {}))},
                    "business_impact": "Improves responsiveness on mid-range phones, increasing completion rates for forms, signups, and event actions.",
                }
            )
        if "unused-css-rules" in opp_ids:
            recs.append(
                {
                    "priority": "P2",
                    "title": "Remove unused CSS",
                    "why_it_matters": "Excess CSS increases render cost and can block rendering.",
                    "how_to_fix": "Purge unused CSS, reduce page-builder global styles, and split critical vs non-critical CSS.",
                    "evidence": {"source": "pagespeed", "opportunity_id": "unused-css-rules", "summary": _format_opportunity(opp_map.get("unused-css-rules", {}))},
                    "business_impact": "Improves perceived speed and scrolling smoothness, keeping users engaged longer on content pages.",
                }
            )
        if "modern-image-formats" in opp_ids or "uses-optimized-images" in opp_ids:
            recs.append(
                {
                    "priority": "P1",
                    "title": "Optimize images (next-gen + compression)",
                    "why_it_matters": "Large images are a common root cause of slow LCP and high data usage on mobile.",
                    "how_to_fix": "Serve AVIF/WebP, compress hero images aggressively, and ensure correct sizing via `srcset`.",
                    "evidence": {"source": "pagespeed", "opportunity_id": "modern-image-formats" if "modern-image-formats" in opp_ids else "uses-optimized-images", "summary": _format_opportunity(opp_map.get("modern-image-formats", {}) or opp_map.get("uses-optimized-images", {}))},
                    "business_impact": "Reduces load time and data usage, improving engagement and conversion for mobile users.",
                }
            )
        if "uses-text-compression" in opp_ids:
            recs.append(
                {
                    "priority": "P2",
                    "title": "Enable text compression (Brotli/Gzip)",
                    "why_it_matters": "Compression reduces transfer size for HTML/CSS/JS and speeds up initial load.",
                    "how_to_fix": "Enable Brotli (preferred) or Gzip at CDN/origin and verify `content-encoding` headers.",
                    "evidence": {"source": "pagespeed", "opportunity_id": "uses-text-compression", "summary": _format_opportunity(opp_map.get("uses-text-compression", {}))},
                    "business_impact": "Faster first load on slow connections improves retention and reduces drop-offs before users see key content.",
                }
            )

    # UX checks-driven recs (from Playwright)
    ux = findings.get("ux_checks") or []
    if isinstance(ux, list) and ux:
        horiz = [x for x in ux if isinstance(x, dict) and x.get("hasHorizontalScroll")]
        if horiz:
            recs.append(
                {
                    "priority": "P1",
                    "title": "Fix horizontal overflow on small screens",
                    "why_it_matters": "Horizontal scroll usually indicates broken responsive layout and causes poor UX.",
                    "how_to_fix": "Identify offending elements (wide containers/images/tables), add responsive CSS, and ensure `max-width: 100%` for media.",
                    "evidence": {"source": "playwright", "signal": "hasHorizontalScroll", "examples": horiz[:3]},
                    "business_impact": "Prevents frustration and bounce on mobile, improving the likelihood users reach membership/signup CTAs.",
                }
            )
        nocta = [x for x in ux if isinstance(x, dict) and not x.get("hasAboveFoldCTA") and x.get("viewport") == "mobile"]
        if nocta:
            recs.append(
                {
                    "priority": "P2",
                    "title": "Ensure a clear above-the-fold CTA on mobile",
                    "why_it_matters": "If key actions are not visible above the fold, users drop off and conversions suffer.",
                    "how_to_fix": "Add a primary CTA in the hero area, keep it visible without scrolling, and reduce hero height on mobile.",
                    "evidence": {"source": "playwright", "signal": "hasAboveFoldCTA=false", "examples": nocta[:3]},
                    "business_impact": "Improves conversion by reducing the time-to-action for users who are ready to join/register/contact.",
                }
            )

    return recs


def render_markdown_report(result: dict) -> str:
    site = result.get("site", {})
    seo = result.get("seo_home", {})
    wp = result.get("wordpress", {})
    wp_assets = result.get("wp_assets", {})
    external = result.get("external_platforms", {})
    event_regs = result.get("event_registration", {})
    common = result.get("common_files", {})
    sitemap = result.get("sitemap_analysis", {})
    links = result.get("sampled_pages", [])
    recs = result.get("recommendations", [])
    llm_sections = result.get("llm_sections")
    screenshots = result.get("screenshots") or []
    pagespeed_summary = result.get("pagespeed_summary")
    ux_checks = result.get("ux_checks") or []
    executive_summary = result.get("executive_summary")
    section_intros = result.get("section_intros") or {}
    closing_summary = result.get("closing_summary")

    def line(v: str | None) -> str:
        return v if v else "Not observed"

    md = []
    md.append(f"# Website Audit Report\n")
    md.append(f"**Website URL**: {site.get('url')}\n")
    md.append(f"**Generated at**: {site.get('generated_at')}\n")

    if isinstance(executive_summary, dict):
        md.append("\n## Executive Summary\n")
        intro = (section_intros.get("Executive Summary") if isinstance(section_intros, dict) else None)
        if intro:
            md.append(f"{intro}\n\n")
        md.append(f"- **Overall score**: {executive_summary.get('overall_score')}/100\n")
        md.append("- **Key findings**:\n")
        for k in (executive_summary.get("key_findings") or [])[:6]:
            md.append(f"  - {k}\n")
        md.append("- **Next 7 days plan**:\n")
        for k in (executive_summary.get("next_7_days_plan") or [])[:6]:
            md.append(f"  - {k}\n")

    md.append("\n## Ideal Overview (Objectives)\n")
    intro = (section_intros.get("Ideal Overview") if isinstance(section_intros, dict) else None)
    if intro:
        md.append(f"{intro}\n\n")
    if isinstance(llm_sections, dict) and llm_sections.get("ideal_overview"):
        md.append(f"{llm_sections.get('ideal_overview')}\n")
    else:
        md.append("This website should clearly communicate its mission/value, guide users to key actions (membership, events, contact), and support discoverability via search.\n")

    md.append("\n## Website Overview\n")
    intro = (section_intros.get("Website Overview") if isinstance(section_intros, dict) else None)
    if intro:
        md.append(f"{intro}\n\n")
    if isinstance(llm_sections, dict) and llm_sections.get("website_overview"):
        md.append(f"{llm_sections.get('website_overview')}\n\n")
    else:
        md.append(f"- **Title**: {line(seo.get('title'))}\n")
        md.append(f"- **Meta description**: {line(seo.get('meta_description'))}\n")

    if isinstance(llm_sections, dict) and llm_sections.get("key_features"):
        md.append("\n### Key Features (LLM)\n")
        for f in (llm_sections.get("key_features") or [])[:12]:
            md.append(f"- {f}\n")

    md.append("\n## Technology Stack Baseline (Best-effort)\n")
    intro = (section_intros.get("Technology Stack") if isinstance(section_intros, dict) else None)
    if intro:
        md.append(f"{intro}\n\n")
    md.append(f"- **WordPress likely**: {wp.get('is_wordpress_likely')}\n")
    if wp.get("wp_version_hint"):
        md.append(f"- **WordPress version hint**: {wp.get('wp_version_hint')}\n")
    if wp.get("generator_tag"):
        md.append(f"- **Generator tag**: {wp.get('generator_tag')}\n")

    if wp_assets.get("themes"):
        md.append("\n### Themes (Detected)\n")
        for t in wp_assets["themes"][:10]:
            ver = f" (ver hints: {', '.join(t['version_hints'])})" if t.get("version_hints") else ""
            name = f" — {t['name_hint']}" if t.get("name_hint") else ""
            md.append(f"- **{t['slug']}**{name}{ver}\n")
    if wp_assets.get("plugins"):
        md.append("\n### Plugins (Detected)\n")
        for p in wp_assets["plugins"][:30]:
            ver = f" (ver hints: {', '.join(p['version_hints'])})" if p.get("version_hints") else ""
            name = f" — {p['name_hint']}" if p.get("name_hint") else ""
            md.append(f"- **{p['slug']}**{name}{ver}\n")

    md.append("\n## Content Structure (Sample)\n")
    intro = (section_intros.get("Content Structure") if isinstance(section_intros, dict) else None)
    if intro:
        md.append(f"{intro}\n\n")
    md.append(f"- **Sampled pages**: {len(links)}\n")
    for u in links[:20]:
        md.append(f"  - {u}\n")
    if len(links) > 20:
        md.append("  - ...\n")

    md.append("\n## SEO & Indexing Checks\n")
    intro = (section_intros.get("SEO & Indexing") if isinstance(section_intros, dict) else None)
    if intro:
        md.append(f"{intro}\n\n")
    md.append(f"- **Canonical**: {line(seo.get('canonical'))}\n")
    md.append(f"- **Robots meta**: {line(seo.get('robots_meta'))}\n")
    md.append(f"- **H1 count (homepage)**: {seo.get('h1_count')}\n")
    md.append(f"- **robots.txt**: {common.get('robots_txt', {})}\n")
    md.append(f"- **sitemaps (candidates)**: {common.get('sitemap_candidates', [])}\n")

    if isinstance(sitemap, dict) and sitemap.get("found"):
        counts = sitemap.get("counts") or {}
        md.append("\n## Content Structure (From Sitemap)\n")
        md.append(f"- **Sitemap**: {sitemap.get('sitemap_url')}\n")
        md.append(f"- **URLs analyzed**: {sitemap.get('total_urls_sampled')}\n")
        md.append("- **Estimated counts**:\n")
        for key in ("pages", "posts", "events", "initiatives"):
            md.append(f"  - {key}: {counts.get(key, 0)}\n")
        if (sitemap.get("examples") or {}).get("events"):
            md.append("- **Example events**:\n")
            for u in sitemap["examples"]["events"][:5]:
                md.append(f"  - {u}\n")
    elif isinstance(sitemap, dict) and sitemap.get("reason"):
        md.append("\n## Content Structure (From Sitemap)\n")
        md.append(f"- Not available: {sitemap.get('reason')}\n")

    md.append("\n## External Platforms & Social Links (Best-effort)\n")
    intro = (section_intros.get("Membership/Login") if isinstance(section_intros, dict) else None)
    if intro:
        md.append(f"{intro}\n\n")
    external_hosts = (external.get("external_hosts") or []) if isinstance(external, dict) else []
    if not external_hosts:
        md.append("- No external platforms detected from homepage links.\n")
    else:
        for h in external_hosts[:10]:
            purposes = ", ".join(h.get("purposes") or []) or "unknown purpose"
            md.append(f"- **{h['host']}**: {purposes}\n")
            for ex in (h.get("examples") or [])[:3]:
                label = f" — {ex['text']}" if ex.get("text") else ""
                md.append(f"  - {ex['url']}{label}\n")

    md.append("\n## Event Registration (Best-effort)\n")
    intro = (section_intros.get("Event Registration") if isinstance(section_intros, dict) else None)
    if intro:
        md.append(f"{intro}\n\n")
    reg_hosts = (event_regs.get("external_registration_hosts") or []) if isinstance(event_regs, dict) else []
    if not reg_hosts:
        md.append("- No external registration hosts detected (or event pages not checked).\n")
    else:
        md.append(f"- **Event pages checked**: {event_regs.get('checked')}\n")
        for h in reg_hosts[:8]:
            md.append(f"- **{h['host']}**: event registration\n")
            for ex in (h.get("examples") or [])[:3]:
                label = f" — {ex['text']}" if ex.get("text") else ""
                md.append(f"  - {ex['url']}{label}\n")

    md.append("\n## Performance\n")
    intro = (section_intros.get("Performance") if isinstance(section_intros, dict) else None)
    if intro:
        md.append(f"{intro}\n\n")
    if result.get("pagespeed") is None:
        md.append("- **Metrics**: Not collected (no PageSpeed API key configured)\n")
        md.append("- **Suggestions**:\n")
        md.append("  - Optimize images (prefer WebP/AVIF)\n")
        md.append("  - Minify/compress CSS/JS\n")
        md.append("  - Enable caching + CDN\n")
    else:
        md.append("- **Metrics**: Collected via PageSpeed Insights\n")
        if isinstance(pagespeed_summary, dict):
            mob = pagespeed_summary.get("mobile") or {}
            desk = pagespeed_summary.get("desktop") or {}
            if mob:
                md.append("### Mobile\n")
                md.append(f"- **Scores**: {mob.get('scores')}\n")
                md.append(f"- **Core metrics**: {mob.get('metrics')}\n")
                if mob.get("top_opportunities"):
                    md.append("- **Top opportunities (estimated savings)**:\n")
                    for o in (mob.get("top_opportunities") or [])[:6]:
                        md.append(f"  - {_format_opportunity(o)}\n")
            if desk:
                md.append("\n### Desktop\n")
                md.append(f"- **Scores**: {desk.get('scores')}\n")
                md.append(f"- **Core metrics**: {desk.get('metrics')}\n")
                if desk.get("top_opportunities"):
                    md.append("- **Top opportunities (estimated savings)**:\n")
                    for o in (desk.get("top_opportunities") or [])[:6]:
                        md.append(f"  - {_format_opportunity(o)}\n")

    if ux_checks:
        md.append("\n## UX Checks (Automated)\n")
        intro = (section_intros.get("UX Checks") if isinstance(section_intros, dict) else None)
        if intro:
            md.append(f"{intro}\n\n")
        # summarize counts
        try:
            horiz = sum(1 for x in ux_checks if isinstance(x, dict) and x.get("hasHorizontalScroll"))
            nocta = sum(1 for x in ux_checks if isinstance(x, dict) and x.get("viewport") == "mobile" and not x.get("hasAboveFoldCTA"))
            md.append(f"- **Horizontal overflow detections**: {horiz}\n")
            md.append(f"- **Mobile above-the-fold CTA missing**: {nocta}\n")
        except Exception:
            md.append("- UX checks collected.\n")

    if screenshots:
        md.append("\n## Screenshots\n")
        intro = (section_intros.get("Screenshots") if isinstance(section_intros, dict) else None)
        if intro:
            md.append(f"{intro}\n\n")
        for s in screenshots[:12]:
            md.append(f"- **{s.get('viewport')} — {s.get('page_label')}**: {s.get('public_url')}\n")

    md.append("\n## Recommendations (Prioritized)\n")
    intro = (section_intros.get("Recommendations") if isinstance(section_intros, dict) else None)
    if intro:
        md.append(f"{intro}\n\n")
    if not recs:
        md.append("- No recommendations generated.\n")
    for r in recs:
        md.append(f"- **{r['priority']} — {r['title']}**\n")
        md.append(f"  - Why: {r['why_it_matters']}\n")
        md.append(f"  - How: {r['how_to_fix']}\n")
        if r.get("business_impact"):
            md.append(f"  - Business impact: {r.get('business_impact')}\n")
        if isinstance(r.get("evidence"), dict):
            md.append(f"  - Evidence: {r.get('evidence')}\n")

    if isinstance(llm_sections, dict) and llm_sections.get("front_end_audit"):
        md.append("\n## Front-end Audit & Recommendations (LLM)\n")
        intro = (section_intros.get("Front-end Audit") if isinstance(section_intros, dict) else None)
        if intro:
            md.append(f"{intro}\n\n")
        for it in (llm_sections.get("front_end_audit") or [])[:12]:
            md.append(f"- **{it.get('priority', 'P2')} — {it.get('area')}**: {it.get('issue')}\n")
            md.append(f"  - Recommendation: {it.get('recommendation')}\n")
            if it.get("impact"):
                md.append(f"  - Impact: {it.get('impact')}\n")

    if isinstance(llm_sections, dict) and llm_sections.get("seo_recommendations"):
        md.append("\n## SEO Enhancements (LLM)\n")
        intro = (section_intros.get("SEO Enhancements") if isinstance(section_intros, dict) else None)
        if intro:
            md.append(f"{intro}\n\n")
        for s in (llm_sections.get("seo_recommendations") or [])[:10]:
            md.append(f"- {s}\n")
    # Always add stronger rule-based SEO suggestions too (to avoid weak LLM output)
    if result.get("seo_recommendations_rule_based"):
        md.append("\n## SEO Enhancements (Rule-based)\n")
        rb = (result.get("seo_recommendations_rule_based") or [])[:12]
        llm_list = (llm_sections.get("seo_recommendations") or []) if isinstance(llm_sections, dict) else []
        llm_norm = {str(x).strip().lower() for x in llm_list if isinstance(x, str)}
        for s in rb:
            if isinstance(s, str) and s.strip().lower() in llm_norm:
                continue
            md.append(f"- {s}\n")

    if isinstance(llm_sections, dict) and llm_sections.get("performance_recommendations"):
        md.append("\n## Performance Suggestions (LLM)\n")
        intro = (section_intros.get("Performance Suggestions") if isinstance(section_intros, dict) else None)
        if intro:
            md.append(f"{intro}\n\n")
        for s in (llm_sections.get("performance_recommendations") or [])[:10]:
            md.append(f"- {s}\n")

    if isinstance(llm_sections, dict) and llm_sections.get("assumptions"):
        md.append("\n## Assumptions (LLM)\n")
        intro = (section_intros.get("Assumptions") if isinstance(section_intros, dict) else None)
        if intro:
            md.append(f"{intro}\n\n")
        for a in (llm_sections.get("assumptions") or [])[:10]:
            md.append(f"- {a}\n")

    md.append("\n## Closing Summary\n")
    intro = (section_intros.get("Closing Summary") if isinstance(section_intros, dict) else None)
    if intro:
        md.append(f"{intro}\n\n")
    if isinstance(llm_sections, dict) and llm_sections.get("closing_summary"):
        md.append(f"{llm_sections.get('closing_summary')}\n")
    elif closing_summary:
        md.append(f"{closing_summary}\n")
    else:
        md.append("This audit highlights the highest-impact performance and UX priorities. Implement the P1 items first, then re-run PageSpeed and validate UX on key mobile journeys.\n")

    return "".join(md)


def run_audit(url: str, depth: int = 10, include_screenshots: bool = False) -> dict:
    start = datetime.now(timezone.utc).isoformat()
    url = str(url)

    home = fetch_html(url)
    if home.error or not home.html:
        raise RuntimeError(f"Failed to fetch homepage: {home.error or 'no html'}")

    base_url = f"{urlparse(home.url).scheme}://{urlparse(home.url).netloc}/"
    home_seo = detect_seo_basics(base_url=base_url, html=home.html)
    wp = detect_wordpress(home.html)
    wp_assets = detect_wp_assets(base_url=base_url, html=home.html)

    link_items = extract_link_items(home.url, home.html)
    discovered = [it["url"] for it in link_items]
    sampled: list[str] = []
    for u in discovered:
        if not _same_host(u, base_url):
            continue
        if not _should_include_sampled_url(u):
            continue
        sampled.append(u)
        if len(sampled) >= depth:
            break

    common = check_common_files(base_url)
    sitemap_analysis = analyze_sitemaps(base_url=base_url, common_files=common)
    event_registration = detect_event_registration_links(base_url=base_url, sitemap_analysis=sitemap_analysis)
    psi = pagespeed_insights(url=home.url)
    psi_summary = summarize_pagespeed(psi)
    external_platforms = detect_external_platforms(base_url=base_url, link_items=link_items)

    job = get_current_job()
    job_id = (job.id if job else "no-job-id")
    screenshots_payload = {"saved": [], "errors": []}
    if include_screenshots:
        pages_for_shots = select_screenshot_pages(
            home_url=home.url,
            base_url=base_url,
            link_items=link_items,
            sitemap_analysis=sitemap_analysis,
        )
        screenshots_payload = capture_screenshots(job_id=job_id, base_url=base_url, page_urls=pages_for_shots)

    screenshots_saved = screenshots_payload.get("saved") or []
    ux_checks = attach_screenshot_urls_to_ux_checks(
        ux_checks=(screenshots_payload.get("ux_checks") or []),
        screenshots=screenshots_saved,
    )

    result = {
        "site": {
            "url": home.url,
            "generated_at": start,
            "base_url": base_url,
        },
        "homepage": {
            "status_code": home.status_code,
            "server_headers": {
                k.lower(): v
                for k, v in home.headers.items()
                if k.lower()
                in {
                    "server",
                    "x-powered-by",
                    "content-security-policy",
                    "strict-transport-security",
                    "x-frame-options",
                    "x-content-type-options",
                    "referrer-policy",
                }
            },
        },
        "seo_home": home_seo,
        "wordpress": wp,
        "wp_assets": wp_assets,
        "external_platforms": external_platforms,
        "common_files": common,
        "sitemap_analysis": sitemap_analysis,
        "event_registration": event_registration,
        "sampled_pages": sampled,
        "pagespeed": psi,
        "pagespeed_summary": psi_summary,
        "screenshots": screenshots_saved,
        "screenshot_errors": screenshots_payload.get("errors") or [],
        "ux_checks": ux_checks,
    }
    result["recommendations"] = summarize_recommendations(result)
    result["executive_summary"] = build_executive_summary(result)
    result["section_intros"] = build_section_intros(result)
    result["seo_recommendations_rule_based"] = build_rule_based_seo_recommendations(result)
    result["closing_summary"] = "Prioritize the P1 issues first (performance + mobile UX), then verify improvements in PageSpeed and re-test key conversion journeys."
    # Optional LLM narrative layer
    if llm_is_configured():
        # pass only stable, non-huge findings
        llm_input = {
            "site": result.get("site"),
            "homepage": result.get("homepage"),
            "seo_home": result.get("seo_home"),
            "wordpress": result.get("wordpress"),
            "wp_assets": result.get("wp_assets"),
            "common_files": result.get("common_files"),
            "sitemap_analysis": result.get("sitemap_analysis"),
            "external_platforms": result.get("external_platforms"),
            "event_registration": result.get("event_registration"),
            "pagespeed_collected": result.get("pagespeed") is not None,
            "pagespeed_summary": result.get("pagespeed_summary"),
            "recommendations": result.get("recommendations"),
            "executive_summary": result.get("executive_summary"),
            "section_intros": result.get("section_intros"),
            "seo_recommendations_rule_based": result.get("seo_recommendations_rule_based"),
            "closing_summary": result.get("closing_summary"),
        }
        result["llm_sections"] = generate_llm_sections(llm_input)
        sanitize_llm_sections(result)
    # If LLM returned its own executive summary, prefer it (but keep deterministic as fallback)
    if isinstance(result.get("llm_sections"), dict) and isinstance(result["llm_sections"].get("executive_summary"), dict):
        result["executive_summary"] = result["llm_sections"]["executive_summary"]
    # Prefer LLM section intros/closing when present
    if isinstance(result.get("llm_sections"), dict) and isinstance(result["llm_sections"].get("section_intros"), dict):
        result["section_intros"] = result["llm_sections"]["section_intros"]
    if isinstance(result.get("llm_sections"), dict) and isinstance(result["llm_sections"].get("closing_summary"), str):
        result["closing_summary"] = result["llm_sections"]["closing_summary"]
    result["report_markdown"] = render_markdown_report(result)
    return result

