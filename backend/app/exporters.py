from __future__ import annotations

import io
from datetime import datetime
from typing import Any


def _safe_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return str(v)
    return str(v)


def _now_label() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d")


def build_docx(result: dict) -> bytes:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    doc = Document()

    site = result.get("site", {}) if isinstance(result, dict) else {}
    url = site.get("url", "")
    generated_at = site.get("generated_at", "")
    section_intros = result.get("section_intros") or {}
    llm = result.get("llm_sections") or {}

    def add_intro(section_key: str) -> None:
        intro = section_intros.get(section_key) if isinstance(section_intros, dict) else None
        if intro:
            doc.add_paragraph(_safe_str(intro))

    # Title
    title = doc.add_paragraph()
    run = title.add_run("Website Audit Report")
    run.bold = True
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER

    meta = doc.add_paragraph()
    meta.add_run("Website URL: ").bold = True
    meta.add_run(_safe_str(url))
    meta = doc.add_paragraph()
    meta.add_run("Generated at: ").bold = True
    meta.add_run(_safe_str(generated_at))

    # Executive Summary
    ex = result.get("executive_summary") or {}
    doc.add_heading("Executive Summary", level=1)
    add_intro("Executive Summary")
    if isinstance(ex, dict):
        doc.add_paragraph(f"Overall score: {ex.get('overall_score', '')}/100")
        doc.add_paragraph("Key findings:", style=None)
        for k in (ex.get("key_findings") or [])[:8]:
            doc.add_paragraph(_safe_str(k), style="List Bullet")
        doc.add_paragraph("Next 7 days plan:", style=None)
        for k in (ex.get("next_7_days_plan") or [])[:8]:
            doc.add_paragraph(_safe_str(k), style="List Bullet")

    # Ideal Overview (Objectives)
    doc.add_heading("Ideal Overview (Objectives)", level=1)
    add_intro("Ideal Overview")
    ideal = llm.get("ideal_overview") if isinstance(llm, dict) else None
    doc.add_paragraph(
        _safe_str(ideal)
        if ideal
        else "This website should clearly communicate its mission/value, guide users to key actions (membership, events, contact), and support discoverability via search."
    )

    # Website overview + key features
    doc.add_heading("Website Overview", level=1)
    add_intro("Website Overview")
    seo_home = result.get("seo_home") or {}
    wov = llm.get("website_overview") if isinstance(llm, dict) else None
    if wov:
        doc.add_paragraph(_safe_str(wov))
    if seo_home.get("title"):
        doc.add_paragraph(f"Title: {_safe_str(seo_home.get('title'))}")
    if seo_home.get("meta_description"):
        doc.add_paragraph(f"Meta description: {_safe_str(seo_home.get('meta_description'))}")
    kf = llm.get("key_features") if isinstance(llm, dict) else None
    if isinstance(kf, list) and kf:
        doc.add_heading("Key Features", level=2)
        for f in kf[:15]:
            doc.add_paragraph(_safe_str(f), style="List Bullet")

    # Technology stack
    doc.add_heading("Technology Stack (Best-effort)", level=1)
    add_intro("Technology Stack")
    wp = result.get("wordpress") or {}
    doc.add_paragraph(f"WordPress likely: {_safe_str(wp.get('is_wordpress_likely'))}")
    if wp.get("wp_version_hint"):
        doc.add_paragraph(f"WordPress version hint: {_safe_str(wp.get('wp_version_hint'))}")

    wp_assets = result.get("wp_assets") or {}
    themes = wp_assets.get("themes") or []
    plugins = wp_assets.get("plugins") or []
    if themes:
        doc.add_heading("Themes (Detected)", level=2)
        for t in themes[:15]:
            slug = t.get("slug")
            hint = t.get("name_hint")
            doc.add_paragraph(f"{slug}" + (f" — {hint}" if hint else ""), style="List Bullet")
    if plugins:
        doc.add_heading("Plugins (Detected)", level=2)
        for p in plugins[:25]:
            slug = p.get("slug")
            hint = p.get("name_hint")
            doc.add_paragraph(f"{slug}" + (f" — {hint}" if hint else ""), style="List Bullet")

    # Content structure
    doc.add_heading("Content Structure (Sample)", level=1)
    add_intro("Content Structure")
    sampled = result.get("sampled_pages") or []
    doc.add_paragraph(f"Sampled pages: {_safe_str(len(sampled))}")
    for u in sampled[:25]:
        doc.add_paragraph(_safe_str(u), style="List Bullet")

    sitemap = result.get("sitemap_analysis") or {}
    doc.add_heading("Content Structure (From Sitemap)", level=1)
    if isinstance(sitemap, dict) and sitemap.get("found"):
        doc.add_paragraph(f"Sitemap: {_safe_str(sitemap.get('sitemap_url'))}")
        doc.add_paragraph(f"URLs analyzed: {_safe_str(sitemap.get('total_urls_sampled'))}")
        counts = sitemap.get("counts") or {}
        doc.add_paragraph("Estimated counts:")
        for key in ("pages", "posts", "events", "initiatives"):
            doc.add_paragraph(f"{key}: {_safe_str(counts.get(key, 0))}", style="List Bullet")
    else:
        if isinstance(sitemap, dict) and sitemap.get("reason"):
            doc.add_paragraph(f"Not available: {_safe_str(sitemap.get('reason'))}")

    # SEO & indexing
    doc.add_heading("SEO & Indexing Checks", level=1)
    add_intro("SEO & Indexing")
    common = result.get("common_files") or {}
    doc.add_paragraph(f"Canonical: {_safe_str(seo_home.get('canonical'))}")
    doc.add_paragraph(f"Robots meta: {_safe_str(seo_home.get('robots_meta'))}")
    doc.add_paragraph(f"H1 count (homepage): {_safe_str(seo_home.get('h1_count'))}")
    doc.add_paragraph(f"robots.txt: {_safe_str(common.get('robots_txt'))}")
    doc.add_paragraph(f"sitemaps (candidates): {_safe_str(common.get('sitemap_candidates'))}")

    # External platforms
    doc.add_heading("External Platforms & Social Links (Best-effort)", level=1)
    add_intro("Membership/Login")
    external = result.get("external_platforms") or {}
    external_hosts = (external.get("external_hosts") or []) if isinstance(external, dict) else []
    if not external_hosts:
        doc.add_paragraph("No external platforms detected from homepage links.")
    else:
        for h in external_hosts[:10]:
            purposes = ", ".join(h.get("purposes") or []) or "unknown purpose"
            doc.add_paragraph(f"{_safe_str(h.get('host'))}: {purposes}", style="List Bullet")
            for ex0 in (h.get("examples") or [])[:3]:
                label = f" — {ex0.get('text')}" if ex0.get("text") else ""
                doc.add_paragraph(f"{_safe_str(ex0.get('url'))}{label}", style="List Bullet")

    # Event registration
    doc.add_heading("Event Registration (Best-effort)", level=1)
    add_intro("Event Registration")
    event_regs = result.get("event_registration") or {}
    reg_hosts = (event_regs.get("external_registration_hosts") or []) if isinstance(event_regs, dict) else []
    if not reg_hosts:
        doc.add_paragraph("No external registration hosts detected (or event pages not checked).")
    else:
        doc.add_paragraph(f"Event pages checked: {_safe_str(event_regs.get('checked'))}")
        for h in reg_hosts[:10]:
            doc.add_paragraph(f"{_safe_str(h.get('host'))}: event registration", style="List Bullet")
            for ex0 in (h.get("examples") or [])[:3]:
                label = f" — {ex0.get('text')}" if ex0.get("text") else ""
                doc.add_paragraph(f"{_safe_str(ex0.get('url'))}{label}", style="List Bullet")

    # Performance table
    doc.add_heading("Performance (PageSpeed Insights)", level=1)
    add_intro("Performance")
    ps = result.get("pagespeed_summary") or {}
    if not ps:
        doc.add_paragraph("Metrics not collected.")
    else:
        for strat in ("mobile", "desktop"):
            blob = ps.get(strat)
            if not isinstance(blob, dict) or not blob:
                continue
            doc.add_heading(strat.capitalize(), level=2)
            scores = blob.get("scores") or {}
            metrics = blob.get("metrics") or {}

            table = doc.add_table(rows=1, cols=2)
            hdr = table.rows[0].cells
            hdr[0].text = "Metric"
            hdr[1].text = "Value"

            def add_row(k: str, v: Any):
                row = table.add_row().cells
                row[0].text = k
                row[1].text = _safe_str(v)

            add_row("Scores", scores)
            for k in ["lcp", "fcp", "cls", "tbt", "speed_index", "inp"]:
                add_row(k.upper(), (metrics.get(k) or {}).get("display") if isinstance(metrics.get(k), dict) else metrics.get(k))

            opps = blob.get("top_opportunities") or []
            if opps:
                doc.add_paragraph("Top opportunities (estimated savings):")
                for o in opps[:8]:
                    title = o.get("title") or o.get("id")
                    dv = o.get("displayValue") or ""
                    doc.add_paragraph(f"{title} — {dv}".strip(" —"), style="List Bullet")

    # UX checks
    ux = result.get("ux_checks") or []
    if isinstance(ux, list) and ux:
        doc.add_heading("UX Checks (Automated)", level=1)
        add_intro("UX Checks")
        for item in ux[:15]:
            if not isinstance(item, dict):
                continue
            label = _safe_str(item.get("page_label") or item.get("page_url") or "")
            vp = _safe_str(item.get("viewport") or "")
            hs = _safe_str(item.get("hasHorizontalScroll"))
            cta = _safe_str(item.get("hasAboveFoldCTA"))
            doc.add_paragraph(f"{vp} — {label} | horizontal_scroll={hs} | above_fold_cta={cta}", style="List Bullet")

    # Recommendations
    doc.add_heading("Recommendations (Prioritized)", level=1)
    add_intro("Recommendations")
    recs = result.get("recommendations") or []
    if not recs:
        doc.add_paragraph("No recommendations generated.")
    else:
        for r in recs[:20]:
            p = doc.add_paragraph()
            p.add_run(f"{r.get('priority')} — {r.get('title')}").bold = True
            doc.add_paragraph(f"Why: {_safe_str(r.get('why_it_matters'))}")
            doc.add_paragraph(f"How: {_safe_str(r.get('how_to_fix'))}")
            if r.get("business_impact"):
                doc.add_paragraph(f"Business impact: {_safe_str(r.get('business_impact'))}")
            if r.get("evidence"):
                doc.add_paragraph(f"Evidence: {_safe_str(r.get('evidence'))}")

    # LLM sections (front-end audit + SEO + performance + assumptions)
    if isinstance(llm, dict) and llm.get("front_end_audit"):
        doc.add_heading("Front-end Audit & Recommendations (LLM)", level=1)
        add_intro("Front-end Audit")
        for it in (llm.get("front_end_audit") or [])[:15]:
            if not isinstance(it, dict):
                continue
            p = doc.add_paragraph()
            p.add_run(f"{_safe_str(it.get('priority'))} — {_safe_str(it.get('area'))}").bold = True
            doc.add_paragraph(f"Issue: {_safe_str(it.get('issue'))}")
            doc.add_paragraph(f"Recommendation: {_safe_str(it.get('recommendation'))}")
            doc.add_paragraph(f"Impact: {_safe_str(it.get('impact'))}")

    doc.add_heading("SEO Enhancements", level=1)
    add_intro("SEO Enhancements")
    seo_llm = llm.get("seo_recommendations") if isinstance(llm, dict) else None
    if isinstance(seo_llm, list) and seo_llm:
        for s in seo_llm[:12]:
            doc.add_paragraph(_safe_str(s), style="List Bullet")
    seo_rb = result.get("seo_recommendations_rule_based") or []
    if isinstance(seo_rb, list) and seo_rb:
        doc.add_paragraph("Rule-based additions:")
        for s in seo_rb[:12]:
            doc.add_paragraph(_safe_str(s), style="List Bullet")

    if isinstance(llm, dict) and llm.get("performance_recommendations"):
        doc.add_heading("Performance Suggestions (LLM)", level=1)
        add_intro("Performance Suggestions")
        for s in (llm.get("performance_recommendations") or [])[:12]:
            doc.add_paragraph(_safe_str(s), style="List Bullet")

    if isinstance(llm, dict) and llm.get("assumptions"):
        doc.add_heading("Assumptions (LLM)", level=1)
        add_intro("Assumptions")
        for a in (llm.get("assumptions") or [])[:12]:
            doc.add_paragraph(_safe_str(a), style="List Bullet")

    # Screenshots (links)
    shots = result.get("screenshots") or []
    if shots:
        doc.add_heading("Screenshots", level=1)
        add_intro("Screenshots")
        for s in shots[:20]:
            doc.add_paragraph(f"{s.get('viewport')} — {s.get('page_label')}: {s.get('public_url')}", style="List Bullet")

    # Closing summary
    doc.add_heading("Closing Summary", level=1)
    add_intro("Closing Summary")
    closing = llm.get("closing_summary") if isinstance(llm, dict) else None
    closing_fallback = result.get("closing_summary")
    doc.add_paragraph(_safe_str(closing) if closing else _safe_str(closing_fallback))

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def build_pdf(result: dict) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=LETTER, leftMargin=0.8 * inch, rightMargin=0.8 * inch, topMargin=0.8 * inch, bottomMargin=0.8 * inch)
    story = []

    site = result.get("site", {}) if isinstance(result, dict) else {}
    url = site.get("url", "")
    generated_at = site.get("generated_at", "")

    story.append(Paragraph("<b>Website Audit Report</b>", styles["Title"]))
    story.append(Spacer(1, 10))
    story.append(Paragraph(f"<b>Website URL:</b> {url}", styles["Normal"]))
    story.append(Paragraph(f"<b>Generated at:</b> {generated_at}", styles["Normal"]))
    story.append(Spacer(1, 12))

    section_intros = result.get("section_intros") or {}
    llm = result.get("llm_sections") or {}

    def add_intro(section_key: str):
        intro = section_intros.get(section_key) if isinstance(section_intros, dict) else None
        if intro:
            story.append(Paragraph(_safe_str(intro), styles["Normal"]))
            story.append(Spacer(1, 6))

    ex = result.get("executive_summary") or {}
    story.append(Paragraph("<b>Executive Summary</b>", styles["Heading1"]))
    add_intro("Executive Summary")
    if isinstance(ex, dict):
        story.append(Paragraph(f"Overall score: {ex.get('overall_score','')}/100", styles["Normal"]))
        kf = (ex.get("key_findings") or [])[:8]
        if kf:
            data = [["Key findings"]] + [[_safe_str(x)] for x in kf]
            t = Table(data, colWidths=[6.5 * inch])
            t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#111827")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("GRID", (0, 0), (-1, -1), 0.25, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
            story.append(t)
        story.append(Spacer(1, 10))

    story.append(Paragraph("<b>Ideal Overview (Objectives)</b>", styles["Heading1"]))
    add_intro("Ideal Overview")
    ideal = llm.get("ideal_overview") if isinstance(llm, dict) else None
    story.append(
        Paragraph(
            _safe_str(ideal)
            if ideal
            else "This website should clearly communicate its mission/value, guide users to key actions (membership, events, contact), and support discoverability via search.",
            styles["Normal"],
        )
    )
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>Website Overview</b>", styles["Heading1"]))
    add_intro("Website Overview")
    seo_home = result.get("seo_home") or {}
    wov = llm.get("website_overview") if isinstance(llm, dict) else None
    if wov:
        story.append(Paragraph(_safe_str(wov), styles["Normal"]))
    if seo_home.get("title"):
        story.append(Paragraph(f"<b>Title:</b> {_safe_str(seo_home.get('title'))}", styles["Normal"]))
    if seo_home.get("meta_description"):
        story.append(Paragraph(f"<b>Meta description:</b> {_safe_str(seo_home.get('meta_description'))}", styles["Normal"]))
    kf = llm.get("key_features") if isinstance(llm, dict) else None
    if isinstance(kf, list) and kf:
        story.append(Paragraph("<b>Key Features</b>", styles["Heading2"]))
        for f in kf[:12]:
            story.append(Paragraph(f"• {_safe_str(f)}", styles["Normal"]))
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>Technology Stack (Best-effort)</b>", styles["Heading1"]))
    add_intro("Technology Stack")
    wp = result.get("wordpress") or {}
    story.append(Paragraph(f"WordPress likely: {_safe_str(wp.get('is_wordpress_likely'))}", styles["Normal"]))
    wp_assets = result.get("wp_assets") or {}
    themes = wp_assets.get("themes") or []
    plugins = wp_assets.get("plugins") or []
    if themes:
        story.append(Paragraph("<b>Themes (Detected)</b>", styles["Heading2"]))
        for t in themes[:12]:
            story.append(Paragraph(f"• {_safe_str(t.get('slug'))}", styles["Normal"]))
    if plugins:
        story.append(Paragraph("<b>Plugins (Detected)</b>", styles["Heading2"]))
        for p in plugins[:18]:
            story.append(Paragraph(f"• {_safe_str(p.get('slug'))}", styles["Normal"]))
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>Content Structure (Sample)</b>", styles["Heading1"]))
    add_intro("Content Structure")
    sampled = result.get("sampled_pages") or []
    story.append(Paragraph(f"Sampled pages: {_safe_str(len(sampled))}", styles["Normal"]))
    for u in sampled[:18]:
        story.append(Paragraph(f"• {_safe_str(u)}", styles["Normal"]))
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>SEO & Indexing Checks</b>", styles["Heading1"]))
    add_intro("SEO & Indexing")
    common = result.get("common_files") or {}
    story.append(Paragraph(f"Canonical: {_safe_str(seo_home.get('canonical'))}", styles["Normal"]))
    story.append(Paragraph(f"Robots meta: {_safe_str(seo_home.get('robots_meta'))}", styles["Normal"]))
    story.append(Paragraph(f"H1 count (homepage): {_safe_str(seo_home.get('h1_count'))}", styles["Normal"]))
    story.append(Paragraph(f"robots.txt: {_safe_str(common.get('robots_txt'))}", styles["Normal"]))
    story.append(Paragraph(f"sitemaps (candidates): {_safe_str(common.get('sitemap_candidates'))}", styles["Normal"]))
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>External Platforms & Social Links (Best-effort)</b>", styles["Heading1"]))
    add_intro("Membership/Login")
    external = result.get("external_platforms") or {}
    external_hosts = (external.get("external_hosts") or []) if isinstance(external, dict) else []
    if not external_hosts:
        story.append(Paragraph("No external platforms detected from homepage links.", styles["Normal"]))
    else:
        for h in external_hosts[:8]:
            host = _safe_str(h.get("host"))
            purposes = ", ".join(h.get("purposes") or []) or "unknown purpose"
            story.append(Paragraph(f"• <b>{host}</b>: {purposes}", styles["Normal"]))
            for ex0 in (h.get("examples") or [])[:3]:
                label = f" — {ex0.get('text')}" if ex0.get("text") else ""
                story.append(Paragraph(f"  • {_safe_str(ex0.get('url'))}{label}", styles["Normal"]))
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>Event Registration (Best-effort)</b>", styles["Heading1"]))
    add_intro("Event Registration")
    event_regs = result.get("event_registration") or {}
    reg_hosts = (event_regs.get("external_registration_hosts") or []) if isinstance(event_regs, dict) else []
    if not reg_hosts:
        story.append(Paragraph("No external registration hosts detected (or event pages not checked).", styles["Normal"]))
    else:
        story.append(Paragraph(f"Event pages checked: {_safe_str(event_regs.get('checked'))}", styles["Normal"]))
        for h in reg_hosts[:8]:
            story.append(Paragraph(f"• <b>{_safe_str(h.get('host'))}</b>: event registration", styles["Normal"]))
            for ex0 in (h.get("examples") or [])[:3]:
                label = f" — {ex0.get('text')}" if ex0.get("text") else ""
                story.append(Paragraph(f"  • {_safe_str(ex0.get('url'))}{label}", styles["Normal"]))
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>Performance (PageSpeed Insights)</b>", styles["Heading1"]))
    add_intro("Performance")
    ps = result.get("pagespeed_summary") or {}
    if not ps:
        story.append(Paragraph("Metrics not collected.", styles["Normal"]))
    else:
        for strat in ("mobile", "desktop"):
            blob = ps.get(strat)
            if not isinstance(blob, dict) or not blob:
                continue
            story.append(Paragraph(f"<b>{strat.capitalize()}</b>", styles["Heading2"]))
            scores = blob.get("scores") or {}
            metrics = blob.get("metrics") or {}
            rows = [["Metric", "Value"]]
            rows.append(["Scores", _safe_str(scores)])
            for k in ["lcp", "fcp", "cls", "tbt", "speed_index", "inp"]:
                v = metrics.get(k)
                if isinstance(v, dict):
                    v = v.get("display") or v.get("numericValue")
                rows.append([k.upper(), _safe_str(v)])
            t = Table(rows, colWidths=[1.8 * inch, 4.7 * inch])
            t.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#111827")),
                        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                        ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ]
                )
            )
            story.append(t)
            story.append(Spacer(1, 8))
            opps = blob.get("top_opportunities") or []
            if opps:
                opp_rows = [["Top opportunities (estimated savings)"]] + [[f"{o.get('title') or o.get('id')}: {o.get('displayValue') or ''}".strip()] for o in opps[:8]]
                ot = Table(opp_rows, colWidths=[6.5 * inch])
                ot.setStyle(
                    TableStyle(
                        [
                            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0b1020")),
                            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                            ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ]
                    )
                )
                story.append(ot)
                story.append(Spacer(1, 12))

    story.append(Paragraph("<b>Recommendations (Prioritized)</b>", styles["Heading1"]))
    add_intro("Recommendations")
    recs = result.get("recommendations") or []
    if not recs:
        story.append(Paragraph("No recommendations generated.", styles["Normal"]))
    else:
        for r in recs[:18]:
            story.append(Paragraph(f"<b>{_safe_str(r.get('priority'))} — {_safe_str(r.get('title'))}</b>", styles["Normal"]))
            story.append(Paragraph(f"Why: {_safe_str(r.get('why_it_matters'))}", styles["Normal"]))
            story.append(Paragraph(f"How: {_safe_str(r.get('how_to_fix'))}", styles["Normal"]))
            if r.get("business_impact"):
                story.append(Paragraph(f"Business impact: {_safe_str(r.get('business_impact'))}", styles["Normal"]))
            story.append(Spacer(1, 8))

    ux = result.get("ux_checks") or []
    if isinstance(ux, list) and ux:
        story.append(Paragraph("<b>UX Checks (Automated)</b>", styles["Heading1"]))
        add_intro("UX Checks")
        for item in ux[:12]:
            if not isinstance(item, dict):
                continue
            label = _safe_str(item.get("page_label") or item.get("page_url") or "")
            vp = _safe_str(item.get("viewport") or "")
            hs = _safe_str(item.get("hasHorizontalScroll"))
            cta = _safe_str(item.get("hasAboveFoldCTA"))
            story.append(Paragraph(f"• {vp} — {label} | horizontal_scroll={hs} | above_fold_cta={cta}", styles["Normal"]))
        story.append(Spacer(1, 10))

    if isinstance(llm, dict) and llm.get("front_end_audit"):
        story.append(Paragraph("<b>Front-end Audit & Recommendations (LLM)</b>", styles["Heading1"]))
        add_intro("Front-end Audit")
        for it in (llm.get("front_end_audit") or [])[:10]:
            if not isinstance(it, dict):
                continue
            story.append(Paragraph(f"<b>{_safe_str(it.get('priority'))} — {_safe_str(it.get('area'))}</b>", styles["Normal"]))
            story.append(Paragraph(f"Issue: {_safe_str(it.get('issue'))}", styles["Normal"]))
            story.append(Paragraph(f"Recommendation: {_safe_str(it.get('recommendation'))}", styles["Normal"]))
            story.append(Paragraph(f"Impact: {_safe_str(it.get('impact'))}", styles["Normal"]))
            story.append(Spacer(1, 6))

    # SEO enhancements
    story.append(Paragraph("<b>SEO Enhancements</b>", styles["Heading1"]))
    add_intro("SEO Enhancements")
    seo_llm = llm.get("seo_recommendations") if isinstance(llm, dict) else None
    if isinstance(seo_llm, list) and seo_llm:
        for s in seo_llm[:10]:
            story.append(Paragraph(f"• {_safe_str(s)}", styles["Normal"]))
    seo_rb = result.get("seo_recommendations_rule_based") or []
    if isinstance(seo_rb, list) and seo_rb:
        story.append(Paragraph("<b>Rule-based additions:</b>", styles["Normal"]))
        for s in seo_rb[:10]:
            story.append(Paragraph(f"• {_safe_str(s)}", styles["Normal"]))
    story.append(Spacer(1, 10))

    if isinstance(llm, dict) and llm.get("performance_recommendations"):
        story.append(Paragraph("<b>Performance Suggestions (LLM)</b>", styles["Heading1"]))
        add_intro("Performance Suggestions")
        for s in (llm.get("performance_recommendations") or [])[:10]:
            story.append(Paragraph(f"• {_safe_str(s)}", styles["Normal"]))
        story.append(Spacer(1, 10))

    if isinstance(llm, dict) and llm.get("assumptions"):
        story.append(Paragraph("<b>Assumptions (LLM)</b>", styles["Heading1"]))
        add_intro("Assumptions")
        for a in (llm.get("assumptions") or [])[:10]:
            story.append(Paragraph(f"• {_safe_str(a)}", styles["Normal"]))
        story.append(Spacer(1, 10))

    shots = result.get("screenshots") or []
    if isinstance(shots, list) and shots:
        story.append(Paragraph("<b>Screenshots</b>", styles["Heading1"]))
        add_intro("Screenshots")
        for s in shots[:18]:
            story.append(
                Paragraph(
                    f"• {_safe_str(s.get('viewport'))} — {_safe_str(s.get('page_label'))}: {_safe_str(s.get('public_url'))}",
                    styles["Normal"],
                )
            )
        story.append(Spacer(1, 10))

    # Closing summary
    story.append(Paragraph("<b>Closing Summary</b>", styles["Heading1"]))
    add_intro("Closing Summary")
    closing = llm.get("closing_summary") if isinstance(llm, dict) else None
    closing_fallback = result.get("closing_summary")
    story.append(Paragraph(_safe_str(closing) if closing else _safe_str(closing_fallback), styles["Normal"]))

    doc.build(story)
    return buf.getvalue()

