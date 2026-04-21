from __future__ import annotations

import json
from typing import Any

import httpx

from app.settings import settings


LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "executive_summary": {
            "type": "object",
            "properties": {
                "overall_score": {"type": "integer", "minimum": 0, "maximum": 100},
                "key_findings": {"type": "array", "items": {"type": "string"}},
                "next_7_days_plan": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["overall_score", "key_findings", "next_7_days_plan"],
        },
        "ideal_overview": {"type": "string"},
        "section_intros": {
            "type": "object",
            "additionalProperties": {"type": "string"},
        },
        "website_overview": {"type": "string"},
        "key_features": {"type": "array", "items": {"type": "string"}},
        "front_end_audit": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "area": {"type": "string"},
                    "issue": {"type": "string"},
                    "recommendation": {"type": "string"},
                    "impact": {"type": "string"},
                    "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
                },
                "required": ["area", "issue", "recommendation", "impact", "priority"],
            },
        },
        "seo_recommendations": {"type": "array", "items": {"type": "string"}},
        "performance_recommendations": {"type": "array", "items": {"type": "string"}},
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "closing_summary": {"type": "string"},
    },
    "required": [
        "executive_summary",
        "ideal_overview",
        "section_intros",
        "website_overview",
        "key_features",
        "front_end_audit",
        "seo_recommendations",
        "performance_recommendations",
        "assumptions",
        "closing_summary",
    ],
}


def llm_is_configured() -> bool:
    api_key = settings.llm_api_key or settings.groq_api_key
    return bool(settings.llm_enabled and api_key and settings.llm_model)


def _openai_chat_payload(findings: dict[str, Any]) -> dict[str, Any]:
    system = """
You are a senior website audit consultant with 10+ years of experience in UX, SEO, performance optimization, and conversion rate optimization.

Your job is to analyze structured findings and generate a HIGH-QUALITY, HUMAN-LIKE audit report.

---

🎯 CORE OBJECTIVE:
Convert raw technical findings into meaningful insights, actionable recommendations, and business impact.

---

⚠️ STRICT RULES:

1. DO NOT hallucinate facts or metrics.
2. ONLY use provided findings as evidence.
3. HOWEVER — you ARE expected to:
   - Infer patterns
   - Apply expert reasoning
   - Provide intelligent insights

4. NEVER give generic advice like:
   ❌ "Optimize images"
   ❌ "Use PageSpeed Insights"
   ❌ "Improve SEO"

5. ALWAYS provide:
   ✅ Specific issue
   ✅ Clear recommendation
   ✅ WHY it matters (impact)
   ✅ WHERE applicable (context)

---

📊 PRIORITY DEFINITIONS:

- P0 → Critical (breaks functionality or major UX issue)
- P1 → High impact (affects performance, SEO, or conversions)
- P2 → Medium impact
- P3 → Minor improvement

---

🧠 THINKING GUIDELINES:

When analyzing:

👉 Performance:
- Use actual metrics (LCP, FCP, JS size)
- Explain impact on speed and SEO

👉 UX:
- Use signals like:
  - horizontal scroll
  - missing CTA
- Translate into usability problems

👉 SEO:
- Avoid generic advice
- Connect to indexing, ranking, CTR

👉 Content:
- Comment on structure, scalability, clarity

---

💼 BUSINESS IMPACT (MANDATORY):

Every major issue should answer:
- How does this affect:
  - user experience?
  - conversions?
  - SEO ranking?

---

📦 OUTPUT FORMAT:

Return STRICT JSON only.

---

📌 OUTPUT REQUIREMENTS:

1. executive_summary
- overall_score (0-100) based on provided signals only
- key_findings (3-6 bullets)
- next_7_days_plan (3-6 bullets)

2. ideal_overview
- A detailed “Ideal Overview” of the website: objectives, primary audiences, and what success looks like.

3. section_intros
- A short but detailed intro for each major section. Keys should be:
  Executive Summary, Ideal Overview, Website Overview, Technology Stack, Content Structure,
  SEO & Indexing, Membership/Login, Event Registration, Performance, UX Checks, Screenshots,
  Recommendations, Front-end Audit, SEO Enhancements, Performance Suggestions, Assumptions, Closing Summary.

4. website_overview
- Professional summary (NOT generic)

5. key_features
- Based on actual findings

6. front_end_audit (MOST IMPORTANT)
Each item must include:
- area
- issue (specific)
- recommendation (actionable)
- impact (business + technical)
- priority

7. seo_recommendations
- Specific, contextual (not generic)

8. performance_recommendations
- Based on real metrics/opportunities

9. assumptions
- Only when data is missing
- Use "Based on typical patterns..."

10. closing_summary
- A client-facing closing summary that reiterates the top priorities and expected outcomes.

"Do not repeat findings. Transform them into insights."

---

📌 EXAMPLE STYLE:

Good:
"Issues with horizontal overflow were detected on mobile (scroll width > viewport), which indicates layout breakage. This can negatively impact usability and increase bounce rate."

Bad:
"Improve responsiveness"

---

📌 TONE:
- Professional
- Consultant-level
- Clear and confident
- No fluff

---

Return ONLY JSON. No markdown. No explanation.
""".strip()

    few_shot_examples = [
        {
            "findings_excerpt": {
                "pagespeed_summary": {
                    "mobile": {
                        "scores": {"performance": 48},
                        "metrics": {"lcp": {"display": "6.2 s"}},
                        "top_opportunities": [{"id": "unused-javascript", "displayValue": "Est savings of 250 KiB"}],
                    }
                },
                "ux_checks": [
                    {"page_label": "homepage", "viewport": "mobile", "hasHorizontalScroll": True, "hasAboveFoldCTA": False}
                ],
            },
            "good_output_example": {
                "executive_summary": {
                    "overall_score": 55,
                    "key_findings": [
                        "Mobile UX shows horizontal overflow and the primary CTA is not visible above the fold, which can increase bounce and reduce signups.",
                        "Mobile LCP is slow (6.2s), likely driven by heavy assets and unused JavaScript.",
                    ],
                    "next_7_days_plan": [
                        "Fix horizontal overflow on mobile by identifying the widest container and applying responsive constraints.",
                        "Reduce unused JavaScript (estimated 250 KiB savings) by removing unused widgets/plugins and deferring non-critical scripts.",
                    ],
                },
                "website_overview": "The site provides a clear value proposition, but mobile-first usability and performance issues are likely suppressing conversion.",
                "key_features": ["Membership/lead capture journeys", "Content and event pages"],
                "front_end_audit": [
                    {
                        "area": "Mobile layout",
                        "issue": "Horizontal overflow detected on mobile, indicating elements exceed viewport width.",
                        "recommendation": "Audit the hero and header containers for fixed widths; apply `max-width: 100%` to media and ensure padding/margins don’t exceed viewport.",
                        "impact": "Reduces frustration and bounce on mobile, improving engagement and conversion likelihood.",
                        "priority": "P1",
                    }
                ],
                "seo_recommendations": ["If meta descriptions are missing on high-traffic pages, add unique descriptions to improve CTR."],
                "performance_recommendations": [
                    "Remove unused JavaScript (estimated 250 KiB) by eliminating unused widgets and deferring non-critical scripts to improve LCP and interactivity."
                ],
                "assumptions": ["Based on typical patterns, large hero images and third-party scripts may be contributing to slow LCP."],
            },
        }
    ]

    user = {
        "task": "Generate human-style audit sections from findings.",
        "findings": findings,
        "few_shot_examples": few_shot_examples,
        "output_json_schema": LLM_SCHEMA,
    }
    return {
        "model": settings.llm_model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(user)},
        ],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
    }


def generate_llm_sections(findings: dict[str, Any]) -> dict[str, Any] | None:
    if not llm_is_configured():
        return None

    # OpenAI-compatible providers:
    # - OpenAI default: https://api.openai.com
    # - Groq OpenAI-compat: https://api.groq.com/openai
    base_url = settings.llm_base_url or ("https://api.groq.com/openai" if settings.groq_api_key else "https://api.openai.com")
    url = f"{base_url.rstrip('/')}/v1/chat/completions"
    api_key = settings.llm_api_key or settings.groq_api_key
    headers = {"Authorization": f"Bearer {api_key}"}

    payload = _openai_chat_payload(findings)

    with httpx.Client(timeout=60.0, verify=settings.verify_ssl) as client:
        r = client.post(url, headers=headers, json=payload)
        r.raise_for_status()
        data = r.json()

    content = (
        (((data.get("choices") or [])[0] or {}).get("message") or {}).get("content")
        if isinstance(data, dict)
        else None
    )
    if not content:
        return None
    try:
        parsed = json.loads(content)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed

