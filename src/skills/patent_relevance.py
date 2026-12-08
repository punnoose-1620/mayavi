"""Patent-product relevance skill for Mayavi.

Paste one JSON object (patent + candidate products). The local GGUF scores each
product against claim features and returns JSON only.
"""

from __future__ import annotations

import json
import re
from typing import Any

from skills import host
from skills.registry import Skill, register, strip_marks

_SKILL_ID = "patent_relevance"
_N_CTX = 8192
_MIN_CHARS = 80

RULES = """You are a skeptical patent-product relevance analyst for commercial screening.

INPUT JSON fields:
- patent_id, title, client
- features: short claim-feature bullets (technical requirements)
- products: candidates with product_name, company, url only

Do NOT invent facts from brand reputation. Score from product name + company + url path only.

OUTPUT — JSON only, no markdown:
{
  "patent_id": "...",
  "products": [
    {
      "product_name": "...",
      "company": "...",
      "url": "...",
      "score": 0.0,
      "label": "strong|plausible|weak|unrelated",
      "matched_features": ["short phrases copied from features"],
      "rationale": "1 sentence naming what is / is not evidenced"
    }
  ],
  "notes": "optional one-line caveat"
}

LABEL RUBRIC (choose the LOWEST label that fits):
- strong (0.75-1.0): product name or URL clearly names the SAME specific system/compound/process as the patent's distinctive features (not just the broad industry). Expect concrete matched_features that are specific, not preamble.
- plausible (0.45-0.74): same narrow product category that could practice several features, but distinctive claim details (geometry, process params, mechanism) are unproven from name/URL alone.
- weak (0.20-0.44): same technology family / adjacent component / broad brochure line / shared industry words without a credible practice story for the distinctive features.
- unrelated (0.0-0.19): clearly different technology domain, news/press hub, pure homepage, wrong therapeutic class, or invented product.

HARD RULES
1. Score ONLY listed products. Never invent products.
2. Prefer distinctive feature overlap over brand fame or client ownership.
3. Preamble-only features ("A compound", "A process...", "A running gear unit") do NOT justify strong by themselves.
4. Do NOT claim a product "implements all features" unless the name/URL itself evidences those details.
5. Broad lines (e.g. "Industrial Coatings Polymer Dispersions", "Industrial Boilers", "Dampers") are usually weak; at most plausible if the category tightly matches the patent title.
6. Same-domain category cousins stay WEAK, not unrelated — e.g. boilers / waste-heat units vs a flue-gas helical heat-exchanger patent; plate HX vs flue-gas tubular HX is weak (different construction), not strong.
7. Component adjacent to a system patent (damper vs bogie/brake-disc running gear; brake discs vs axle suspension) is weak unless the name matches the distinctive mechanism.
8. Catalog/reagent resellers of a named drug/compound code may be plausible/strong for that named compound; still require the name match. Different drug = unrelated.
9. matched_features: copy short phrases from the provided features list; max 4; only features you can honestly tie to the product name/URL.
10. When unsure between weak and unrelated, prefer weak if the product is in the same technical field as the patent title; prefer unrelated if the field differs.
11. Typical distribution for noisy discovery lists: many weak/unrelated, few plausible, rare strong.
"""

MENU = """Patent relevance skill is on.

Paste one JSON object with patent metadata, claim features, and candidate products.
The local model returns JSON relevance scores for each product."""


def _unwrap(text: str) -> str:
    body = (text or "").strip()
    if body.startswith("```"):
        body = re.sub(r"^```(?:json)?\s*", "", body)
        body = re.sub(r"\s*```$", "", body)
    return body.strip()


def _parse_json(text: str) -> dict[str, Any] | None:
    body = _unwrap(text)
    try:
        data = json.loads(body)
        return data if isinstance(data, dict) else None
    except Exception:
        m = re.search(r"\{.*\}", body, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
            return data if isinstance(data, dict) else None
        except Exception:
            return None


def _label_for_score(score: float) -> str:
    if score >= 0.75:
        return "strong"
    if score >= 0.45:
        return "plausible"
    if score >= 0.20:
        return "weak"
    return "unrelated"


def _looks_broad_name(name: str) -> bool:
    n = name.casefold()
    broad_bits = (
        "dispersions and resins",
        "industrial coatings",
        "industrial boilers",
        "waste heat recovery",
        "polymer dispersions",
        "air suspension",
        "installation system",
        "dampers",
        "components",
        "solutions",
        "portfolio",
        "systems",
    )
    # Short generic endings alone aren't enough; require broad phrasing.
    hits = sum(1 for b in broad_bits if b in n)
    if hits >= 1 and len(n.split()) >= 3:
        return True
    if n.endswith(" dampers") or n.endswith(" boilers"):
        return True
    return False


_TOKEN_RE = re.compile(r"[a-z0-9]+", re.I)
_STOP = {
    "a", "an", "the", "and", "or", "of", "for", "to", "in", "on", "by", "with", "as",
    "unit", "system", "systems", "method", "methods", "use", "thereof", "comprising",
    "comprises", "claim", "claims", "product", "products", "company",
}

# Coarse tech-field buckets so same-domain cousins are not marked unrelated.
_FIELD_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"heat", "heater", "heating", "thermal", "boiler", "boilers", "exchanger", "exchangers", "flue", "waste", "recovery", "tubular", "coil", "helical"}),
    frozenset({"polymer", "dispersion", "dispersions", "emulsion", "coating", "coatings", "binder", "acrylic", "resin", "resins"}),
    frozenset({"axle", "suspension", "trailing", "lift", "chassis", "air"}),
    frozenset({"bogie", "bogies", "running", "gear", "brake", "disc", "rail", "wheel", "torsional", "damper", "dampers"}),
    frozenset({"pcsk9", "compound", "pharmaceutical", "inhibitor", "cholesterol", "ldl"}),
)


def _tokens(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall((text or "").casefold()) if len(t) > 2 and t not in _STOP}


def _same_tech_field(patent_text: str, product_text: str) -> bool:
    p = _tokens(patent_text)
    q = _tokens(product_text)
    if not p or not q:
        return False
    if p & q:
        return True
    for group in _FIELD_GROUPS:
        if (p & group) and (q & group):
            return True
    return False


def _normalize(data: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    wanted = []
    for p in source.get("products") or []:
        if isinstance(p, dict) and (p.get("product_name") or p.get("company")):
            wanted.append(p)

    scored = []
    raw_items = data.get("products") if isinstance(data.get("products"), list) else []
    by_key = {}
    by_name = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        name_k = str(item.get("product_name") or "").strip().casefold()
        company_k = str(item.get("company") or "").strip().casefold()
        by_key[(name_k, company_k)] = item
        if name_k and name_k not in by_name:
            by_name[name_k] = item

    feature_count = len(source.get("features") or [])
    patent_blob = " ".join(
        [
            str(source.get("title") or ""),
            " ".join(str(f) for f in (source.get("features") or [])[:10]),
        ]
    )

    for src in wanted:
        name = str(src.get("product_name") or "").strip()
        company = str(src.get("company") or "").strip()
        key = (name.casefold(), company.casefold())
        item = by_key.get(key) or by_name.get(name.casefold()) or {}
        try:
            score = float(item.get("score"))
        except (TypeError, ValueError):
            score = 0.0
        score = max(0.0, min(1.0, score))
        label = str(item.get("label") or "").strip().lower()
        if label not in {"strong", "plausible", "weak", "unrelated"}:
            label = _label_for_score(score)

        matched = item.get("matched_features")
        if not isinstance(matched, list):
            matched = []
        matched = [str(x).strip() for x in matched if str(x).strip()][:4]
        url = str(src.get("url") or item.get("url") or "").strip()
        product_blob = f"{name} {url}"

        # Soft caps against over-claiming.
        if feature_count and len(matched) >= max(5, feature_count):
            score = min(score, 0.72)
            if label == "strong":
                label = "plausible"
        if _looks_broad_name(name) and label == "strong":
            score = min(score, 0.7)
            label = "plausible"
        # Same technical field with no distinctive evidence → weak, not unrelated.
        if label == "unrelated" and _same_tech_field(patent_blob, product_blob):
            label = "weak"
            score = max(score, 0.25)
        # Keep label/score consistent (label wins if conflict after caps).
        bands = {
            "strong": (0.75, 1.0),
            "plausible": (0.45, 0.74),
            "weak": (0.20, 0.44),
            "unrelated": (0.0, 0.19),
        }
        lo, hi = bands[label]
        if score < lo or score > hi:
            score = min(hi, max(lo, score))

        scored.append(
            {
                "product_name": name,
                "company": company,
                "url": url,
                "score": round(score, 3),
                "label": label,
                "matched_features": matched,
                "rationale": str(item.get("rationale") or "").strip()[:500],
            }
        )

    return {
        "patent_id": str(data.get("patent_id") or source.get("patent_id") or "").strip(),
        "products": scored,
        "notes": str(data.get("notes") or "").strip()[:400],
    }


def _compact_payload(raw: dict[str, Any]) -> dict[str, Any]:
    features = raw.get("features") or raw.get("features_used") or []
    if not isinstance(features, list):
        features = []
    feats = [str(f).strip() for f in features if str(f).strip()][:10]
    products = []
    for p in raw.get("products") or []:
        if not isinstance(p, dict):
            continue
        products.append(
            {
                "product_name": str(p.get("product_name") or "").strip()[:160],
                "company": str(p.get("company") or "").strip()[:120],
                "url": str(p.get("url") or "").strip()[:240],
                # Intentionally omit discovery "evidence" — it circularly asserts matches.
            }
        )
    return {
        "patent_id": str(raw.get("patent_id") or "").strip(),
        "title": str(raw.get("title") or "").strip()[:240],
        "client": str(raw.get("client") or "").strip()[:160],
        "features": feats,
        "products": products[:8],
    }


def analyze(complete, payload: dict[str, Any], status) -> dict[str, Any]:
    compact = _compact_payload(payload)
    status(f"Patent relevance: scoring {compact.get('patent_id') or 'patent'}")
    user = (
        "Score each product skeptically. Prefer weak/unrelated when distinctive "
        "claim details are not evidenced by the product name or URL. JSON only.\n\n"
        + json.dumps(compact, ensure_ascii=False)
    )
    raw = complete(
        [
            {"role": "system", "content": RULES.strip()},
            {"role": "user", "content": user},
        ],
        max_tokens=1600,
    )
    parsed = _parse_json(raw)
    if not parsed:
        return {
            "patent_id": compact.get("patent_id") or "",
            "products": [],
            "notes": "model_returned_unparseable_json",
            "raw": (raw or "")[:2000],
            "ok": False,
        }
    out = _normalize(parsed, compact)
    out["ok"] = True
    return out


def run_turn(
    prompt: str,
    status,
    *,
    device_id: str = "",
    no_model: bool = False,
    complete=None,
) -> dict:
    text = strip_marks(prompt)
    if not text or text.lower() in {"help", "menu", "?"}:
        return host.result(_SKILL_ID, MENU)

    if len(text) < _MIN_CHARS:
        return host.result(
            _SKILL_ID,
            "Paste a JSON object with patent_id, features, and products.",
            ok=False,
            notices=["bad_input"],
        )

    try:
        payload = json.loads(text)
    except Exception:
        return host.result(
            _SKILL_ID,
            "Input must be a single JSON object.",
            ok=False,
            notices=["bad_json"],
        )
    if not isinstance(payload, dict):
        return host.result(_SKILL_ID, "Input must be a JSON object.", ok=False, notices=["bad_json"])

    session = host.ModelSession(complete, no_model)
    try:
        if not session.can_generate():
            return host.result(
                _SKILL_ID,
                "Patent relevance needs a local model. Start Mayavi without --no-model.",
                ok=False,
                notices=["model_unavailable"],
            )
        try:
            writer = session.require()
        except RuntimeError as exc:
            return host.result(
                _SKILL_ID,
                str(exc) or "The local model did not load.",
                ok=False,
                notices=["model_unavailable"],
            )
        result = analyze(writer, payload, status)
        body = json.dumps(result, indent=2, ensure_ascii=False)
        return host.result(
            _SKILL_ID,
            body,
            ok=bool(result.get("ok")),
            notices=[] if result.get("ok") else ["parse_failed"],
            documents=host.write_text(device_id, _SKILL_ID, "relevance.json", body) if device_id else [],
        )
    finally:
        session.close()


register(
    Skill(
        id=_SKILL_ID,
        label="Patent relevance",
        title="Local model only. Paste patent JSON + candidate products; returns relevance scores.",
        run=run_turn,
        flag="patent_relevance",
        ui=False,
    )
)
