# Agentic AI Website Audit Generator (MVP)

Paste a website URL and generate a structured audit report (JSON + Markdown) covering:

- Site overview + key features (best-effort)
- Tech stack hints (best-effort detection)
- Content structure (nav links + discovered pages)
- SEO basics (titles/meta/robots/sitemap checks)
- Performance (optional via Google PageSpeed Insights API)
- Actionable recommendations with priorities

## Run locally (Docker)

```bash
docker compose up --build
```

Open:

- Web UI: `http://localhost:8000/`
- API docs (Swagger): `http://localhost:8000/docs`

## Run locally (without Docker)

Prereqs: Python 3.11+, Redis

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# terminal 1 (API)
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# terminal 2 (worker)
export REDIS_URL="redis://localhost:6379/0"
rq worker -u "$REDIS_URL" audit
```

## Optional: enable PageSpeed Insights

Set an API key to collect real performance metrics:

```bash
export GOOGLE_PSI_API_KEY="..."
```

If not set, the report will include performance guidance but mark metrics as "Not collected".

## Optional: enable LLM-written narrative sections

By default, audits are fully deterministic (crawl + parse + heuristics).

If you enable the LLM layer, the report will additionally include:

- Website overview paragraph
- Key features list
- Front-end audit recommendations (human-style)
- SEO/performance suggestion lists
- Assumptions list (explicitly stated)

Env vars (Docker):

```bash
export LLM_ENABLED=true
# Use either OpenAI (LLM_API_KEY) or Groq (GROQ_API_KEY)
export GROQ_API_KEY="..."
# or:
# export LLM_API_KEY="..."
# optional:
export LLM_MODEL="gpt-4o-mini"
# For Groq (OpenAI-compatible):
export LLM_BASE_URL="https://api.groq.com/openai"
```


