#!/usr/bin/env python3
"""Leonida Wire news checker.

Runs on a schedule (GitHub Actions). It
  1. pulls fresh GTA 6 headlines from Google News RSS (free, no key needed),
  2. asks Claude to sort them, rate how big each one is, and track PC port progress
     (falls back to simple keyword rules if no API key is set),
  3. sends a push notification to your phone through ntfy for really big news,
  4. saves everything to docs/data.json, which the website reads.

Uses only the Python standard library.
"""
import email.utils
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "docs" / "data.json"

API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
MODEL = os.environ.get("MODEL", "").strip() or "claude-haiku-5-5"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = (os.environ.get("NTFY_SERVER", "").strip() or "https://ntfy.sh").rstrip("/")
NOTIFY_MIN = int(os.environ.get("NOTIFY_MIN", "").strip() or 4)  # 4 = big, 5 = huge only
SITE_URL = os.environ.get("SITE_URL", "").strip()

MAX_NEW_PER_RUN = 40
MAX_STORED = 150
MAX_SEEN = 2000
MAX_PUSHES_PER_RUN = 3

# Search queries and the lane they hint at (None = let the classifier decide)
QUERIES = [
    ("GTA 6", None),
    ('"GTA 6" PC', "pc"),
    ('"GTA VI" Rockstar', "official"),
    ('"GTA 6" leak OR rumor OR insider', "rumor"),
]

PC_STAGES = [
    "No PC version announced",
    "Signs of a PC version",
    "PC version officially announced",
    "PC release date set",
    "Out on PC",
]

GTA_RE = re.compile(r"\b(gta\s*-?\s*(6|vi)|grand\s+theft\s+auto\s*(6|vi))\b", re.I)


# ---------------------------------------------------------------- helpers
def log(*a):
    print("[leonida-wire]", *a, flush=True)


def norm_key(title):
    t = re.sub(r"[^a-z0-9 ]+", "", title.lower())
    t = re.sub(r"\s+", " ", t).strip()[:90]
    return hashlib.sha1(t.encode()).hexdigest()[:16]


def load_state():
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state):
    DATA_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- 1. fetch
def fetch_rss(query, lane_hint):
    params = {"q": f"{query} when:7d", "hl": "en-US", "gl": "US", "ceid": "US:en"}
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (LeonidaWire news checker)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        root = ET.fromstring(r.read())
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        src_el = it.find("source")
        source = (src_el.text or "").strip() if src_el is not None else ""
        if source and title.endswith(" - " + source):
            title = title[: -(len(source) + 3)].strip()
        if not title or not GTA_RE.search(title):
            continue
        try:
            dt = email.utils.parsedate_to_datetime(it.findtext("pubDate"))
        except Exception:
            dt = datetime.now(timezone.utc)
        out.append({
            "key": norm_key(title),
            "title": title,
            "url": (it.findtext("link") or "").strip(),
            "source": source,
            "ts": int(dt.timestamp()),
            "date": dt.astimezone(timezone.utc).strftime("%Y-%m-%d"),
            "hint": lane_hint,
        })
    return out


def gather(seen):
    found = {}
    for q, hint in QUERIES:
        try:
            for item in fetch_rss(q, hint):
                if item["key"] in seen:
                    continue
                prev = found.get(item["key"])
                if prev is None or (hint and not prev["hint"]):
                    found[item["key"]] = item
        except Exception as e:
            log(f"search failed for {q!r}: {e}")
    items = sorted(found.values(), key=lambda x: x["ts"], reverse=True)
    return items[:MAX_NEW_PER_RUN]


# ---------------------------------------------------------------- 2a. classify with Claude
def ask_claude(prompt):
    body = json.dumps({
        "model": MODEL,
        "max_tokens": 6000,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "content-type": "application/json",
            "x-api-key": API_KEY,
            "anthropic-version": "2023-06-01",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read())
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    text = text.replace("```json", "").replace("```", "")
    return json.loads(text[text.index("{"): text.rindex("}") + 1])


def classify_ai(new_items, state):
    recent = [i["title"] for i in state.get("items", [])[:30]]
    headlines = [{"id": n, "title": i["title"], "source": i["source"], "date": i["date"]}
                 for n, i in enumerate(new_items)]
    prompt = f"""You are the editor of a GTA 6 (Grand Theft Auto VI) news tracker. Today is {datetime.now(timezone.utc):%Y-%m-%d}.

Current tracker status: {json.dumps(state.get("status") or {})}
Current PC port stage: {state.get("pc_stage", 0)} ({PC_STAGES[state.get("pc_stage", 0)]})
PC stages: {json.dumps(dict(enumerate(PC_STAGES)))}

Headlines already in the tracker (do not repeat these stories):
{json.dumps(recent, ensure_ascii=False)}

New headlines to sort:
{json.dumps(headlines, ensure_ascii=False)}

For each new headline decide:
- keep: false if it is not really about GTA 6, is clickbait or a listicle, or repeats a story already in the tracker or earlier in this batch. Keep only the best version of each story.
- lane: "official" (Rockstar/Take-Two news, trailers, dates, launch), "pc" (anything about a PC version), or "rumor" (leaks, insiders, speculation).
- credibility: "confirmed" only if Rockstar or Take-Two officially said it, "reported" if a reputable outlet reports it as fact, "rumor" otherwise.
- importance 1-5. 5 = huge official news (release date set or changed, new trailer, PC version officially announced or dated, launch). 4 = big credible news (major gameplay reveal, pre-orders open, earnings-call statement about GTA 6 timing, credible major report about PC). 3 = notable. 2 = minor. 1 = filler or opinion.
- summary: one plain sentence (max 25 words) saying what the headline means. Do not invent facts that the headline does not support.

Also:
- status: update release, platforms, pc (each max 12 words) only if these headlines clearly support a change, otherwise return the current values.
- pc_stage: the PC stage these headlines support, with evidence_id set to the headline id that proves it. Never go below the current stage. Stage 2 or higher needs an official Rockstar or Take-Two statement.

Respond with ONLY this JSON, no other text:
{{"items":[{{"id":0,"keep":true,"lane":"official","credibility":"reported","importance":3,"summary":"..."}}],
"status":{{"release":"...","platforms":"...","pc":"..."}},
"pc_stage":{{"stage":0,"evidence_id":null}}}}"""
    return ask_claude(prompt)


# ---------------------------------------------------------------- 2b. fallback rules (no API key)
def classify_rules(new_items):
    out = []
    for n, i in enumerate(new_items):
        t = i["title"].lower()
        if re.search(r"\bpc\b|steam|windows", t):
            lane = "pc"
        elif re.search(r"leak|rumou?r|insider|reportedly|claims|could|might", t):
            lane = "rumor"
        else:
            lane = i["hint"] or "official"
        cred = "rumor" if lane == "rumor" else "reported"
        imp = 2
        if re.search(r"trailer|release date|delay|pre-?order|launch|announc|confirm", t):
            imp = 4 if lane != "rumor" else 3
        out.append({"id": n, "keep": True, "lane": lane, "credibility": cred,
                    "importance": imp, "summary": ""})
    return {"items": out, "status": None, "pc_stage": None}


# ---------------------------------------------------------------- 3. notify
def push(title, message, url=None, priority=4, tags=("video_game",)):
    if not NTFY_TOPIC:
        return
    payload = {"topic": NTFY_TOPIC, "title": title[:120], "message": message[:400],
               "priority": priority, "tags": list(tags)}
    if url:
        payload["click"] = url
        payload["actions"] = [{"action": "view", "label": "Read story", "url": url}]
        if SITE_URL:
            payload["actions"].append({"action": "view", "label": "Open tracker", "url": SITE_URL})
    req = urllib.request.Request(NTFY_SERVER, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20).read()
        log("pushed:", title)
    except Exception as e:
        log("push failed:", e)


# ---------------------------------------------------------------- main
def main():
    state = load_state()
    first_run = not state.get("last_checked")
    state.setdefault("items", [])
    state.setdefault("pc_stage", 0)
    state.setdefault("status", {"release": None, "platforms": None, "pc": None})
    seen = set(state.get("seen", [])) | {i["key"] for i in state["items"]}

    new_items = gather(seen)
    log(f"{len(new_items)} new headlines")

    result = None
    if new_items and API_KEY:
        try:
            result = classify_ai(new_items, state)
            state["ai"] = True
        except Exception as e:
            log("Claude classification failed, using keyword rules:", e)
    if new_items and result is None:
        result = classify_rules(new_items)
        state["ai"] = bool(API_KEY) and state.get("ai", False)

    now = int(time.time())
    kept = []
    if result:
        by_id = {r.get("id"): r for r in result.get("items", []) if isinstance(r, dict)}
        for n, item in enumerate(new_items):
            seen.add(item["key"])
            r = by_id.get(n)
            if not r or not r.get("keep", True):
                continue
            lane = r.get("lane") if r.get("lane") in ("official", "pc", "rumor") else (item["hint"] or "official")
            cred = r.get("credibility") if r.get("credibility") in ("confirmed", "reported", "rumor") else "rumor"
            imp = max(1, min(5, int(r.get("importance") or 2)))
            if cred == "rumor":
                imp = min(imp, 3)  # rumors never trigger a phone alert
            entry = {k: item[k] for k in ("key", "title", "url", "source", "ts", "date")}
            entry.update(lane=lane, credibility=cred, importance=imp,
                         summary=(r.get("summary") or "").strip(), found=now)
            kept.append((n, entry))

        # status snapshot
        st = result.get("status")
        if isinstance(st, dict):
            for k in ("release", "platforms", "pc"):
                if isinstance(st.get(k), str) and st[k].strip():
                    state["status"][k] = st[k].strip()

        # PC port stage, only moves forward and only with solid evidence
        ps = result.get("pc_stage")
        if isinstance(ps, dict):
            try:
                proposed = int(ps.get("stage"))
            except (TypeError, ValueError):
                proposed = state["pc_stage"]
            ev = dict(kept).get(ps.get("evidence_id"))
            ok = ev is not None and (
                (proposed == 1 and ev["credibility"] in ("reported", "confirmed"))
                or (proposed >= 2 and ev["credibility"] == "confirmed")
            )
            if state["pc_stage"] < proposed < len(PC_STAGES) and ok:
                state["pc_stage"] = proposed
                state["pc_stage_updated"] = now
                state["pc_evidence"] = {"title": ev["title"], "url": ev["url"], "source": ev["source"]}
                if not first_run:
                    push(f"PC port update: {PC_STAGES[proposed]}", ev["title"], ev["url"],
                         priority=5, tags=("computer", "rotating_light"))

    # pushes for big stories
    evidence_key = (state.get("pc_evidence") or {}).get("url") if state.get("pc_stage_updated") == now else None
    big = [e for _, e in kept if e["importance"] >= NOTIFY_MIN and e["url"] != evidence_key]
    if first_run:
        push("Leonida Wire is set up",
             f"You'll get an alert here when big GTA 6 news breaks. {len(kept)} stories loaded.",
             SITE_URL or None, priority=3, tags=("white_check_mark",))
    else:
        for e in big[:MAX_PUSHES_PER_RUN]:
            label = {"confirmed": "Official", "reported": "Reported"}.get(e["credibility"], "Rumor")
            push(f"GTA 6 · {label}: {e['title']}", e["summary"] or e["source"], e["url"],
                 priority=5 if e["importance"] == 5 else 4,
                 tags=("rotating_light",) if e["importance"] == 5 else ("video_game",))
        if len(big) > MAX_PUSHES_PER_RUN:
            push(f"{len(big) - MAX_PUSHES_PER_RUN} more big GTA 6 stories",
                 "Open the tracker to see them all.", SITE_URL or None, priority=3)

    # save
    state["items"] = sorted([e for _, e in kept] + state["items"],
                            key=lambda x: x["ts"], reverse=True)[:MAX_STORED]
    state["seen"] = list(seen)[-MAX_SEEN:]
    state["last_checked"] = now
    save_state(state)
    log(f"kept {len(kept)}, big {len(big)}, pc stage {state['pc_stage']}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("run failed:", e)
        sys.exit(1)
