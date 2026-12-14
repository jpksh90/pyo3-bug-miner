"""Stage 4: classify filtered bugs against the category scheme with an LLM (OpenAI-compatible API).

Input:  data/interim/bugs_filtered.jsonl, categories file from config
Output: data/interim/classified.jsonl, data/final/bugs.csv, data/final/proposed_categories.csv,
        data/interim/classifier_prompt.txt (exact system prompt used)

Guarantees: the category/sub-category written to bugs.csv always comes from the scheme (or the
configured 'unclassified/other' label); invented categories are never accepted -- they are logged
to proposed_categories.csv instead. A checkpoint is written after every batch.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Callable

from .common import Checkpoint, dir_for, get_logger, load_categories
from .common.jsonl import append_jsonl, read_jsonl
from .common.text import utcnow_iso, write_csv

log = get_logger()

BUG_FIELDS = [
    "bug_id", "repo", "url", "issue_urls", "pr_urls", "linked_shas", "repo_commit_sha_at_mining", "title",
    "created_at", "closed_at", "merged_at", "matched_keywords", "category", "sub_category", "confidence",
    "justification", "other_reason", "classifier_model", "classifier_model_served", "prompt_sha256", "classified_at",
]
PROPOSED_FIELDS = ["bug_id", "url", "proposed_category", "proposed_sub_category", "description", "source"]

SYSTEM_TEMPLATE = """You are an expert in Rust, Python and the PyO3 bindings library, helping with an empirical study of bugs at the Python-Rust boundary.

Classify the bug described by the user into exactly ONE category (and, where the category defines sub-categories, ONE sub-category) from the scheme below. Use only the category and sub-category names given verbatim.

CATEGORY SCHEME
{scheme}

If no category fits, use the category "{other}" and explain why in "other_reason". Never invent a category in "category" or "sub_category". If you think the scheme is missing a category, you may suggest it in "proposed_category" (this is only a suggestion and is kept separately).

Respond with ONE JSON object and nothing else, with these keys:
  "category": string (a scheme category name, or "{other}")
  "sub_category": string or null (a sub-category of that category, else null)
  "confidence": one of {levels}
  "justification": 1-3 sentences that quote the specific text or code (in double quotes) that supports the label
  "other_reason": string (required when category is "{other}", else "")
  "proposed_category": null or {{"name": string, "sub_category": string or null, "description": string}}
"""


def render_scheme(categories: list[dict[str, Any]]) -> str:
    lines = []
    for c in categories:
        lines.append(f"- {c['name']}: {c.get('description', '')}".rstrip())
        for s in c.get("sub_categories", []):
            lines.append(f"    - {s['name']}: {s.get('description', '')}".rstrip())
    return "\n".join(lines)


def build_system_prompt(cfg: dict[str, Any], categories: list[dict[str, Any]]) -> str:
    s4 = cfg["stage4"]
    return SYSTEM_TEMPLATE.format(
        scheme=render_scheme(categories), other=s4["other_label"], levels=json.dumps(s4["confidence_levels"])
    )


def build_user_prompt(cfg: dict[str, Any], bug: dict[str, Any]) -> str:
    s4 = cfg["stage4"]
    diff_parts, budget = [], s4["max_diff_chars"]
    for f in bug["files"]:
        if budget <= 0:
            break
        patch = (f.get("patch") or "")[:budget]
        budget -= len(patch)
        diff_parts.append(f"--- {f['filename']} ({f['language']})\n{patch}")
    return (
        f"Repository: {bug['repo']}\nBug link: {bug['url']}\n"
        f"Labels: {', '.join(bug.get('labels', [])) or '(none)'}\n\n"
        f"REPORT TEXT\n{bug['text'][: s4['max_text_chars']]}\n\n"
        f"FIX COMMIT MESSAGES\n{chr(10).join(bug.get('commit_messages', []))[:2000]}\n\n"
        f"FIX DIFF (Rust files using PyO3 and bound Python files)\n{chr(10).join(diff_parts) or '(no diff)'}"
    )


def extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("no JSON object in response")
        text = text[start : end + 1]
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("response JSON is not an object")
    return obj


def _sentences(text: str) -> int:
    return len([s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s])


def validate_classification(obj: dict[str, Any], categories: list[dict[str, Any]], cfg: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate against the scheme. Returns (normalized, errors); normalized is None when invalid."""
    s4 = cfg["stage4"]
    errors: list[str] = []
    other = s4["other_label"]
    names = {c["name"]: c for c in categories}
    cat = str(obj.get("category", "")).strip()
    sub = obj.get("sub_category")
    sub = str(sub).strip() if sub not in (None, "", "null") else None
    conf = str(obj.get("confidence", "")).strip().lower()
    just = str(obj.get("justification", "")).strip()
    reason = str(obj.get("other_reason") or "").strip()
    if cat != other and cat not in names:
        errors.append(f"unknown category {cat!r}")
    if cat in names:
        allowed = [s["name"] for s in names[cat].get("sub_categories", [])]
        if sub is not None and sub not in allowed:
            errors.append(f"unknown sub_category {sub!r} for category {cat!r}")
        if allowed and sub is None:
            errors.append(f"category {cat!r} requires one of its sub_categories")
    if cat == other:
        sub = None
        if not reason:
            errors.append("other_reason required for unclassified/other")
    if conf not in s4["confidence_levels"]:
        errors.append(f"invalid confidence {conf!r}")
    if not just or _sentences(just) > 3:
        errors.append("justification must be 1-3 sentences")
    if errors:
        return None, errors
    return {"category": cat, "sub_category": sub, "confidence": conf, "justification": just,
            "other_reason": reason if cat == other else ""}, []


def proposals_from(obj: dict[str, Any], bug: dict[str, Any], categories: list[dict[str, Any]], source: str) -> list[dict[str, Any]]:
    """Collect category suggestions: explicit proposed_category plus any rejected invented names."""
    out = []
    known = {c["name"] for c in categories}
    p = obj.get("proposed_category")
    if isinstance(p, dict) and p.get("name"):
        out.append({"bug_id": bug["bug_id"], "url": bug["url"], "proposed_category": str(p["name"]),
                    "proposed_sub_category": p.get("sub_category") or "", "description": p.get("description") or "",
                    "source": source})
    cat = str(obj.get("category", "")).strip()
    if cat and cat not in known and cat.lower() != "unclassified/other":
        out.append({"bug_id": bug["bug_id"], "url": bug["url"], "proposed_category": cat,
                    "proposed_sub_category": obj.get("sub_category") or "", "description": "model output outside the scheme (rejected)",
                    "source": "rejected_label"})
    return out


LLMCall = Callable[[list[dict[str, str]]], tuple[str, str]]  # messages -> (text, model_served)


def make_openai_call(cfg: dict[str, Any]) -> LLMCall:
    from openai import OpenAI

    s4 = cfg["stage4"]
    key = os.environ.get(s4["api_key_env"]) or "EMPTY"  # some OpenAI-compatible servers need no key
    if key == "EMPTY":
        log.warning("%s is not set; using an empty API key (fine only for keyless local servers)", s4["api_key_env"])
    client = OpenAI(api_key=key, base_url=s4["base_url"])

    def call(messages: list[dict[str, str]]) -> tuple[str, str]:
        resp = client.chat.completions.create(model=s4["model"], messages=messages, temperature=s4["temperature"])
        return resp.choices[0].message.content or "", getattr(resp, "model", s4["model"])

    return call


def classify_one(cfg: dict[str, Any], categories: list[dict[str, Any]], system: str, bug: dict[str, Any],
                 llm: LLMCall) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    s4 = cfg["stage4"]
    messages = [{"role": "system", "content": system}, {"role": "user", "content": build_user_prompt(cfg, bug)}]
    proposals: list[dict[str, Any]] = []
    errors: list[str] = []
    served, raw, norm = s4["model"], "", None
    for attempt in range(s4["max_retries"]):
        raw, served = llm(messages)
        try:
            obj = extract_json(raw)
        except (ValueError, json.JSONDecodeError) as exc:
            errors = [f"unparseable JSON: {exc}"]
            messages = messages[:2] + [{"role": "assistant", "content": raw},
                                       {"role": "user", "content": "Your reply was not a valid JSON object. Reply again with only the JSON object."}]
            continue
        proposals = proposals_from(obj, bug, categories, "model_suggestion")
        norm, errors = validate_classification(obj, categories, cfg)
        if norm:
            break
        messages = messages[:2] + [{"role": "assistant", "content": raw},
                                   {"role": "user", "content": "Invalid: " + "; ".join(errors) + ". Use only names from the scheme (or the unclassified/other label). Reply again with only the JSON object."}]
    if norm is None:
        norm = {"category": s4["other_label"], "sub_category": None, "confidence": "low",
                "justification": "Automatic fallback: the model produced no valid scheme-conformant label.",
                "other_reason": "invalid model output after retries: " + "; ".join(errors)}
    row = {"bug_id": bug["bug_id"], **norm, "classifier_model": s4["model"], "classifier_model_served": served,
           "classified_at": utcnow_iso(), "raw_response": raw}
    return row, proposals


def export(cfg: dict[str, Any], bugs: list[dict[str, Any]], classified: list[dict[str, Any]], prompt_sha: str,
          proposals: list[dict[str, Any]]) -> None:
    final = dir_for(cfg, "final")
    by_id = {r["bug_id"]: r for r in classified}
    rows = []
    for b in bugs:
        c = by_id.get(b["bug_id"])
        if not c:
            continue
        rows.append({
            **{k: b.get(k) for k in ("bug_id", "repo", "url", "repo_commit_sha_at_mining", "title", "created_at", "closed_at", "merged_at")},
            "issue_urls": " ".join(b["issue_urls"]), "pr_urls": " ".join(b["pr_urls"]),
            "linked_shas": " ".join(b["linked_shas"]), "matched_keywords": "; ".join(b["matched_keywords"]),
            **{k: c.get(k) for k in ("category", "sub_category", "confidence", "justification", "other_reason",
                                      "classifier_model", "classifier_model_served", "classified_at")},
            "prompt_sha256": prompt_sha,
        })
    write_csv(final / "bugs.csv", rows, BUG_FIELDS)
    seen, uniq = set(), []
    for p in proposals:
        k = (p["bug_id"], p["proposed_category"], p["proposed_sub_category"])
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    write_csv(final / "proposed_categories.csv", uniq, PROPOSED_FIELDS)


def run(cfg: dict[str, Any], resume: bool = True, llm: LLMCall | None = None) -> dict[str, int]:
    interim = dir_for(cfg, "interim")
    categories = load_categories(cfg)
    system = build_system_prompt(cfg, categories)
    prompt_sha = hashlib.sha256(system.encode()).hexdigest()
    (interim / "classifier_prompt.txt").write_text(system, encoding="utf-8")
    bugs = read_jsonl(interim / "bugs_filtered.jsonl")
    out_path, prop_path = interim / "classified.jsonl", interim / "proposals.jsonl"
    ck = Checkpoint(interim / "stage4.checkpoint.json", resume=resume)
    if not resume:
        out_path.unlink(missing_ok=True)
        prop_path.unlink(missing_ok=True)
    elif ck.get_meta("prompt_sha256") not in (None, prompt_sha):
        raise RuntimeError("category scheme/prompt changed since the checkpoint; rerun without --resume to reclassify")
    ck.set_meta("prompt_sha256", prompt_sha)
    todo = [b for b in bugs if not ck.is_done(b["bug_id"])]
    if todo and llm is None:
        llm = make_openai_call(cfg)
    bs = cfg["stage4"]["batch_size"]
    for i in range(0, len(todo), bs):
        batch, rows, props = todo[i : i + bs], [], []
        for bug in batch:
            row, p = classify_one(cfg, categories, system, bug, llm)  # type: ignore[arg-type]
            row["prompt_sha256"] = prompt_sha
            rows.append(row)
            props += p
        append_jsonl(out_path, rows)
        append_jsonl(prop_path, props)
        for r in rows:
            ck.mark_done(r["bug_id"])  # checkpoint after the batch is durably written
        log.info("stage4: classified %d/%d", min(i + bs, len(todo)), len(todo))
    seen, classified = set(), []
    for r in read_jsonl(out_path):
        if r["bug_id"] not in seen:
            seen.add(r["bug_id"])
            classified.append(r)
    export(cfg, bugs, classified, prompt_sha, read_jsonl(prop_path))
    counts = {"classified": len(classified),
              "unclassified_other": sum(1 for r in classified if r["category"] == cfg["stage4"]["other_label"])}
    log.info("stage4 done: %s", counts)
    return counts


if __name__ == "__main__":
    from .common.cli import stage_main

    raise SystemExit(stage_main(run))
