#!/usr/bin/env python3
"""
Etched mention bot
==================
Finds every new X/Twitter mention of Etched (the AI chip company) and posts it to Slack.
Designed to run on a schedule (GitHub Actions). Stateless except for state.json.

Detection is TIERED for high precision (only the chip company) AND high recall:

  strong structural signals   -> auto-accept                 (near-100% precision, no LLM)
  clear non-tech "etched"     -> drop cheaply                (regex, no LLM)
  bare link, no visible signal -> RESOLVE it:
        external page  -> fetch the article, judge its real content
        X-native page  -> read it via FxTwitter (X Articles + linked tweets), judge that;
                          only if unreadable -> review (never guess)
  ambiguous everything else   -> Claude Haiku judges         (relevant? confidence?)

Routing:
  confident Etched            -> MAIN channel (clean feed of real mentions)
  confident NOT Etched        -> dropped (we looked, it isn't us)
  unsure / unreadable         -> REVIEW thread (nothing vanishes; main stays clean)

Data source : Sorsa API  POST /v3/search-tweets
Judge       : Anthropic Messages API, claude-haiku-4-5, structured outputs (guaranteed JSON)
Delivery    : Slack incoming webhook (main) + optional bot-token thread (review)

Required env:
  SORSA_API_KEY        Sorsa API key
  SLACK_WEBHOOK_URL    incoming webhook for confirmed mentions (main channel)
Optional env:
  ANTHROPIC_API_KEY         enables the Claude judge (without it, ambiguous items go to review)
  SLACK_BOT_TOKEN           xoxb- token; enables threaded REVIEW replies via chat.postMessage
  SLACK_REVIEW_CHANNEL      channel id for the review thread (used with SLACK_BOT_TOKEN)
  SLACK_REVIEW_WEBHOOK_URL  fallback: a separate webhook for review items (if no bot token)
  (if none of the review options are set, review items are logged but NOT sent to main)
"""

import json, os, re, sys, time, html, datetime, urllib.parse, urllib.request, urllib.error

# ------------------------------------------------------------------ config
SORSA_API_KEY = os.environ.get("SORSA_API_KEY", "").strip()
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
SLACK_MAIN    = os.environ.get("SLACK_WEBHOOK_URL", "")
SLACK_BOT_TOKEN     = os.environ.get("SLACK_BOT_TOKEN", "")
SLACK_REVIEW_CHANNEL = os.environ.get("SLACK_REVIEW_CHANNEL", "")
SLACK_REVIEW_WEBHOOK = os.environ.get("SLACK_REVIEW_WEBHOOK_URL", "")

SORSA_BASE = "https://api.sorsa.io/v3/"
JUDGE_MODEL = "claude-haiku-4-5-20251001"
STATE_FILE  = os.path.join(os.path.dirname(__file__), "state.json")

HANDLES  = {"etched", "ubertigavin", "robertwachen"}
FOUNDERS_RE = re.compile(r"\bgavin uberti\b|\brobert wachen\b", re.I)

FIRST_RUN_LOOKBACK_HOURS = 3
OVERLAP_SECONDS = 180
MAX_JUDGE_CALLS = 400
MAX_FETCH = 60            # cap link-resolution fetches per run (excess -> review)
CONF_ACCEPT = 0.6

QUERIES = [
    'etched -filter:retweets',
    '(@Etched OR from:Etched OR to:Etched OR url:etched.com) -filter:retweets',
    '("Etched AI" OR "Etched chip" OR etched.ai OR "Sohu chip" OR "Etched Sohu") -filter:retweets',
    '(Sohu (chip OR inference OR transformer OR ASIC OR Nvidia OR GPU OR datacenter OR Etched)) -filter:retweets',
    '("Gavin Uberti" OR "Robert Wachen" OR @UbertiGavin OR @robertwachen) -filter:retweets',
]

# ------------------------------------------------------------------ tier regexes
TECH_RE = re.compile(
    r"\b(chip|chips|inference|nvidia|tapeout|tape-out|asic|silicon|wafer|gpu|gpus|hbm|"
    r"datacenter|data ?center|megawatt|transformer|transformers|accelerator|compute|foundry|"
    r"tsmc|semiconductor|hardware|rack|flops|mfu|token|tokens|llama|h100|b200|startup|valuation|"
    r"funding|series [a-e]|raise|raised|billion|ai\b)", re.I)
NONTECH_RE = re.compile(
    r"\b(tattoo|glass|wood|wooden|ring|rings|necklace|bracelet|pendant|skin|stone|marble|granite|"
    r"crystal|jewel|jewellery|jewelry|engrav\w*|carv\w*|etched in(?:to)? (my |your |our |the |his |her |their )?"
    r"(memory|mind|heart|soul|brain|history|stone|memories))\b", re.I)
FIGURATIVE_RE = re.compile(
    r"\bforever etched\b|\betched forever\b"
    r"|\betched\s+(?:his|her|their|its|your|my|our)\s+name\b"
    r"|\betched\s+(?:in|into|on|onto)\b[\w\s,'’\-]{0,25}?\b("
    r"memor(?:y|ies)|mind|minds|heart|hearts|soul|souls|brain|bones?|"
    r"histor(?:y|ies)|legacy|folklore|record|records|time|stone|eternity|"
    r"psyche|walls?|skin|layers|writing)\b", re.I)
# Match the brand tokens even when wedged against non-Latin scripts (e.g. Chinese/
# Japanese/Korean have no spaces: "公司Etched宣布"). Lookarounds treat only ASCII
# letters as "part of a word" — so "sketched"/"wretched" still won't match, but
# CJK/space/punctuation neighbors do.
STRONG_TEXT_RE = re.compile(r"etched\.(com|ai)|@etched(?![a-z0-9_])", re.I)
ETCHED_WORD_RE = re.compile(r"(?<![a-z])etched(?![a-z])", re.I)
SOHU_WORD_RE   = re.compile(r"(?<![a-z])sohu(?![a-z])", re.I)
# ONLY the real company domain is an auto-accept signal from a URL. A link whose
# path merely contains the word "etched" (e.g. a news slug like
# ".../legacy-etched-forever-...") is NOT — that word is common in headlines, so
# those go to the judge (via fetch+judge), never a blind accept.
URL_SIGNAL_RE  = re.compile(r"\betched\.(com|ai)\b", re.I)

# ------------------------------------------------------------------ http helpers
def _get_json(url, headers, retries=4):
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (attempt + 1)); continue
            raise
        except Exception:
            if attempt == retries - 1: raise
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("retries exhausted: " + url)

def _post_json(url, payload, headers=None, retries=4):
    body = json.dumps(payload).encode()
    hdr = {"Content-Type": "application/json"}
    if headers: hdr.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdr, method="POST")
    if url.startswith(SORSA_BASE):
        req.add_unredirected_header("ApiKey", SORSA_API_KEY)
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (attempt + 1)); continue
            raise
        except Exception:
            if attempt == retries - 1: raise
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("retries exhausted: POST " + url)

def fetch_url_text(url):
    """Fetch a linked page and return (final_url, cleaned_text) or (None, None).
    Used to resolve bare-link tweets: we read the article to judge its real topic."""
    if not url or not url.lower().startswith(("http://", "https://")):
        return (None, None)
    try:
        req = urllib.request.Request(url, headers={"User-Agent":
              "Mozilla/5.0 (compatible; EtchedMentionBot/1.0; +https://etched.com)"})
        with urllib.request.urlopen(req, timeout=10) as r:
            final = r.geturl()
            ctype = (r.headers.get("Content-Type") or "").lower()
            if "html" not in ctype and "text" not in ctype:
                return (final, None)
            raw = r.read(400_000)
        t = raw.decode("utf-8", "ignore")
        t = re.sub(r"(?is)<(script|style|noscript|template).*?</\1>", " ", t)
        t = re.sub(r"(?s)<[^>]+>", " ", t)
        t = re.sub(r"\s+", " ", html.unescape(t)).strip()
        return (final, t[:40_000])   # keep enough that a deep mention isn't cut off
    except Exception:
        return (None, None)

# ------------------------------------------------------------------ X data
def _tweet(t):
    """Keep the classifier, Slack formatter and popularity scores on one shape."""
    user = t.get("user") or {}
    urls = [{"url": e["link"]} for e in t.get("entities") or []
            if e.get("type") == "url" and e.get("link")]
    return {
        "id": t["id"], "text": t["full_text"], "createdAt": t["created_at"],
        "lang": t.get("lang"), "inReplyToUsername": t.get("in_reply_to_username"),
        "author": {"userName": user.get("username"), "followers": user.get("followers_count")},
        "entities": {"urls": urls},
        "quoted_tweet": _tweet(t["quoted_status"]) if t.get("quoted_status") else None,
        "retweeted_tweet": _tweet(t["retweeted_status"]) if t.get("retweeted_status") else None,
        "likeCount": t.get("likes_count", 0), "retweetCount": t.get("retweet_count", 0),
        "quoteCount": t.get("quote_count", 0), "replyCount": t.get("reply_count", 0),
        "bookmarkCount": t.get("bookmark_count", 0), "viewCount": t.get("view_count", 0),
    }

def sorsa_tweets(route, payload, max_pages=1):
    if not SORSA_API_KEY:
        raise RuntimeError("Set SORSA_API_KEY before reading X")
    out, cursors = [], set()
    for _ in range(max_pages):
        data = json.loads(_post_json(SORSA_BASE + route, payload))
        if not isinstance(data.get("tweets"), list):
            raise ValueError("Missing tweets in Sorsa response")
        out.extend(_tweet(t) for t in data["tweets"])
        cursor = data.get("next_cursor")
        if not cursor or cursor in cursors:
            break
        cursors.add(cursor)
        payload = dict(payload, next_cursor=cursor)
    return out

def search(query, since_epoch, max_pages=15):
    return sorsa_tweets("search-tweets", {
        "query": f"{query} since_time:{since_epoch}", "order": "latest",
    }, max_pages)

def author_of(sub):
    if isinstance(sub, dict):
        a = sub.get("author")
        if isinstance(a, dict): return (a.get("userName") or "").lower()
    return ""

def mentions(t):
    out = set()
    ents = t.get("entities") or {}
    for m in (ents.get("user_mentions") or []):
        u = (m.get("screen_name") or m.get("username") or "").lower()
        if u: out.add(u)
    for m in re.findall(r"@([A-Za-z0-9_]{1,15})", t.get("text") or ""):
        out.add(m.lower())
    return out

def expanded_urls(t):
    ents = t.get("entities") or {}
    out = []
    for u in (ents.get("urls") or []):
        e = u.get("expanded_url") or u.get("url")
        if e: out.append(e)
    return out

def _is_x_native(url):
    host = urllib.parse.urlparse(url).netloc.lower()
    return any(h == host or host.endswith("." + h) for h in ("x.com", "twitter.com"))

X_STATUS_ID_RE = re.compile(r"(?:x\.com|twitter\.com)/[^/?#]+/status/(\d+)", re.I)

def fetch_x_native_text(t, url=""):
    """Read X-native content that x.com won't serve anonymously (article pages
    return a JS shell). The public FxTwitter mirror serves the full text of a
    tweet AND any long-form X Article attached to it. Try the tweet's own id
    first (covers the common 'author published an X Article' case — the article
    rides on the tweet), then the id of a linked tweet. Returns text or None;
    the caller falls back to review, so a FxTwitter outage = old behavior."""
    ids = [str(t.get("id") or "")]
    m = X_STATUS_ID_RE.search(url or "")
    if m and m.group(1) not in ids:
        ids.append(m.group(1))
    for tid in ids:
        if not tid:
            continue
        try:
            d = _get_json(f"https://api.fxtwitter.com/status/{tid}",
                          {"User-Agent": "EtchedMentionBot/1.0 (+https://etched.com)"}, retries=2)
        except Exception:
            continue
        tw = (d or {}).get("tweet") or {}
        parts = []
        art = tw.get("article") or {}
        if art:
            blocks = ((art.get("content") or {}).get("blocks")) or []
            body = " ".join(b.get("text", "") for b in blocks if isinstance(b, dict)).strip()
            parts += [art.get("title") or "", body or art.get("preview_text") or ""]
        if tid != str(t.get("id") or ""):
            parts.append(tw.get("text") or "")   # a linked tweet's text is new info; our own isn't
        text = " ".join(p for p in parts if p).strip()
        if text:
            return text[:40_000]   # X articles run 10-40k chars; don't cut the mention off
    return None

def relevant_excerpt(text, limit=3500):
    """What the judge reads for resolved pages. Long articles bury the brand
    mention (often 10k+ chars in), so a blind head-truncation can cut it out
    entirely. Return the lede plus a window around every etched/sohu hit."""
    if not text or len(text) <= limit:
        return text
    hits = sorted(mt.start() for rx in (ETCHED_WORD_RE, SOHU_WORD_RE)
                  for mt in rx.finditer(text))
    parts, prev_end = [text[:800]], 800
    used = 800
    for pos in hits:
        s, e = max(pos - 300, prev_end), min(pos + 400, len(text))
        if s >= e:
            continue
        if used + (e - s) > limit:
            break
        parts.append(text[s:e]); used += e - s; prev_end = e
    return " … ".join(parts)

# ------------------------------------------------------------------ tiered classifier
def structural(t):
    """Return (decision, extra) where decision is
    accept | reject | maybe | fetch | fetch_x.  For 'fetch'/'fetch_x', extra=[url]."""
    reasons, txt = [], t.get("text") or ""
    ms = mentions(t)
    urls = expanded_urls(t)
    url_blob = " ".join(urls)
    if ms & HANDLES:                                         reasons.append("mentions:@" + ",@".join(sorted(ms & HANDLES)))
    if (t.get("inReplyToUsername") or "").lower() in HANDLES: reasons.append("reply_to_company")
    if author_of(t.get("quoted_tweet")) in HANDLES:          reasons.append("quotes_company")
    if author_of(t.get("retweeted_tweet")) in HANDLES:       reasons.append("retweets_company")
    if STRONG_TEXT_RE.search(txt):                           reasons.append("etched.com/@etched/etched.ai")
    if FOUNDERS_RE.search(txt):                              reasons.append("founder_name")
    if SOHU_WORD_RE.search(txt) and TECH_RE.search(txt):     reasons.append("sohu+tech")
    if URL_SIGNAL_RE.search(url_blob):                       reasons.append("etched_url")
    if reasons:
        return "accept", reasons

    # cheap reject for clear non-company "etched" (objects / figurative idioms)
    if ETCHED_WORD_RE.search(txt) and not TECH_RE.search(txt) and (
            NONTECH_RE.search(txt) or FIGURATIVE_RE.search(txt)):
        return "reject", ["nontech_context"]

    # visible "etched"/"sohu" but ambiguous -> judge on the tweet text
    if ETCHED_WORD_RE.search(txt) or SOHU_WORD_RE.search(txt):
        return "maybe", []

    # NO visible signal: the search matched hidden linked content. Resolve it.
    ext = [u for u in urls if not _is_x_native(u)]
    if ext:
        return "fetch", [ext[0]]
    # X-native (or no) link: x.com can't be fetched directly, but X Articles
    # and linked tweets can be read via FxTwitter -> fetch_x. If that fails,
    # main() sends it to review — never guess.
    return "fetch_x", urls[:1]

def judge(t, content=None):
    """Ask Claude Haiku with structured outputs (guaranteed JSON).
    If `content` is given (resolved article text), judge that instead of the tweet."""
    if not ANTHROPIC_KEY:
        return None
    author = ((t.get("author") or {}).get("userName")) or "unknown"
    if content:
        user = (f"Author: @{author}\nThe tweet is just a link. "
                f"Content of the linked page / X article (may be excerpted around "
                f"brand-keyword hits):\n{relevant_excerpt(content, 3500)}")
    else:
        txt = (t.get("text") or "").strip()
        quoted = t.get("quoted_tweet") or {}
        qtxt = (quoted.get("text") or "").strip() if isinstance(quoted, dict) else ""
        user = f"Author: @{author}\nTweet: {txt}" + (f"\nQuoted tweet: {qtxt}" if qtxt else "")
    system = (
        "You classify tweets/links for a media-monitoring bot at Etched, an AI-chip startup. "
        "Etched builds 'Sohu', an ASIC specialized for transformer inference, and competes with "
        "Nvidia/GPUs; its founders are Gavin Uberti (CEO) and Robert Wachen. "
        "Decide whether this is ABOUT Etched the company, its chip Sohu, its people, or its news. "
        "Beware false positives: 'etched' is a common English word (tattoos, glass/wood engraving, "
        "'etched in history/memory', 'etched his name', and semiconductor etching as a manufacturing "
        "STEP are all NOT the company); 'Sohu' is also a large Chinese internet company (Sohu.com)."
    )
    schema = {"type": "object", "additionalProperties": False,
              "properties": {"relevant": {"type": "boolean"},
                             "confidence": {"type": "number"},
                             "reason": {"type": "string"}},
              "required": ["relevant", "confidence", "reason"]}
    payload = {"model": JUDGE_MODEL, "max_tokens": 200, "system": system,
               "messages": [{"role": "user", "content": user}],
               "output_config": {"format": {"type": "json_schema", "schema": schema}}}
    try:
        raw = _post_json("https://api.anthropic.com/v1/messages", payload,
                         headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01"})
        data = json.loads(raw)
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        return json.loads(text)
    except Exception as e:
        print(f"  [judge error] {e}", flush=True)
        return None

# ------------------------------------------------------------------ translation
# Twitter lang codes that mean "no real language" (media-only, undetermined, art)
NO_LANG = {"", "en", "und", "zxx", "qme", "qam", "qst", "qht", "art"}

def tweet_needs_translation(t):
    return (t.get("lang") or "").lower() not in NO_LANG

def translate(text):
    """Translate a non-English post to English via Haiku (same model as the
    judge). Returns {"language": "Spanish", "translation": "..."} or None —
    None means leave the original untouched (already English / call failed)."""
    if not ANTHROPIC_KEY or not text:
        return None
    schema = {"type": "object", "additionalProperties": False,
              "properties": {"is_english": {"type": "boolean"},
                             "language": {"type": "string"},
                             "translation": {"type": "string"}},
              "required": ["is_english", "language", "translation"]}
    system = ("You translate social-media posts to English for a media-monitoring bot. "
              "Report the source language by its English name (e.g. 'Spanish', 'Japanese') and "
              "translate the post faithfully and naturally, keeping @handles, #hashtags, URLs, "
              "ticker symbols and emoji as they are. If the post is already English or has no "
              "real text, set is_english=true and translation to an empty string.")
    payload = {"model": JUDGE_MODEL, "max_tokens": 1200, "system": system,
               "messages": [{"role": "user", "content": text[:2500]}],
               "output_config": {"format": {"type": "json_schema", "schema": schema}}}
    try:
        raw = _post_json("https://api.anthropic.com/v1/messages", payload,
                         headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01"})
        data = json.loads(raw)
        out = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        v = json.loads(out)
        if v.get("is_english") or not (v.get("translation") or "").strip():
            return None
        return {"language": (v.get("language") or "another language").strip(),
                "translation": v["translation"].strip()}
    except Exception as e:
        print(f"  [translate error] {e}", flush=True)
        return None

# ------------------------------------------------------------------ slack
def fmt_count(n):
    try: n = int(n or 0)
    except (TypeError, ValueError): return str(n)
    if n >= 1_000_000: return (f"{n/1_000_000:.1f}".rstrip("0").rstrip(".")) + "M"
    if n >= 1_000:     return (f"{n/1_000:.1f}".rstrip("0").rstrip(".")) + "k"
    return str(n)

REASON_LABELS = {
    "unresolved_link":      "couldn't read the link",
    "uncertain":            "judge unsure",
    "judge_unavailable":    "judge unavailable",
    "cap_reached_unjudged": "volume spike, not judged",
    "fetch_cap":            "volume spike, link not checked",
}

def review_note(reasons, verdict):
    why = "; ".join(REASON_LABELS.get(r, r) for r in (reasons or [])) or "unsure"
    if verdict and "uncertain" in (reasons or []):
        why = f"judge unsure ({verdict.get('confidence')})"
    return why

def quote(text):
    """Slack-quote every line, not just the first."""
    return "\n>".join(text.splitlines())

def build_msg(t, reasons, verdict, kind):
    txt = (t.get("text") or "").strip()
    author = (t.get("author") or {})
    handle = author.get("userName") or "unknown"
    followers = author.get("followers") or author.get("followersCount") or 0
    url = t.get("url") or t.get("twitterUrl") or f"https://x.com/{handle}/status/{t.get('id')}"
    likes = t.get("likeCount", 0); rts = t.get("retweetCount", 0); views = t.get("viewCount", 0)

    tlabel = None
    if txt and tweet_needs_translation(t):
        tr = translate(txt)
        if tr:
            txt = tr["translation"]
            tlabel = f":globe_with_meridians: Translated from {tr['language']}"
    if len(txt) > 700: txt = txt[:697] + "..."
    if not txt: txt = "_(no text — shared a link)_"

    header = f"*<{url}|X Post by @{handle}>*"
    if kind != "main":
        header += f"\n_needs a look: {review_note(reasons, verdict)}_"
    stats = (f"❤️ {fmt_count(likes)} · 🔁 {fmt_count(rts)} · 👁 {fmt_count(views)}"
             f" · {fmt_count(followers)} followers")
    ctx = ([{"type": "mrkdwn", "text": tlabel}] if tlabel else []) + [{"type": "mrkdwn", "text": stats}]
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": f"{header}\n>{quote(txt)}"}},
        {"type": "context", "elements": ctx},
    ]
    fb = (f"X Post by @{handle}: {url}" if kind == "main"
          else f"Needs a look — X post by @{handle}: {url}")
    return fb, blocks

def slack_webhook(webhook, fallback, blocks):
    _post_json(webhook, {"text": fallback, "blocks": blocks})

def slack_api(token, channel, fallback, blocks, thread_ts=None):
    payload = {"channel": channel, "text": fallback, "blocks": blocks}
    if thread_ts: payload["thread_ts"] = thread_ts
    raw = _post_json("https://slack.com/api/chat.postMessage", payload,
                     headers={"Authorization": f"Bearer {token}"})
    d = json.loads(raw)
    if not d.get("ok"):
        print(f"  [slack api error] {d.get('error')}", flush=True); return None
    return d.get("ts")

def review_anchor_ts(state):
    """One 'review queue' anchor message per UTC day; review items reply under it."""
    date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    anchors = state.setdefault("review_anchors", {})
    if anchors.get(date):
        return anchors[date]
    ts = slack_api(SLACK_BOT_TOKEN, SLACK_REVIEW_CHANNEL,
                   f"Etched mention — review queue ({date})",
                   [{"type": "section", "text": {"type": "mrkdwn",
                     "text": f":mag: *Review queue — {date}*\nItems I couldn't confirm either way. "
                             f"Replies below — glance and ignore if not relevant."}}])
    if ts: anchors[date] = ts
    return ts

# ------------------------------------------------------------------ state
def load_state():
    try:
        with open(STATE_FILE) as f: return json.load(f)
    except Exception:
        return {"seen_ids": [], "last_run_epoch": 0}

def save_state(state):
    state["seen_ids"] = state["seen_ids"][-8000:]
    with open(STATE_FILE, "w") as f: json.dump(state, f, indent=1)

# ------------------------------------------------------------------ main
def main():
    if not SORSA_API_KEY or not SLACK_MAIN:
        print("FATAL: set SORSA_API_KEY and SLACK_WEBHOOK_URL", file=sys.stderr); sys.exit(1)
    dry = "--dry" in sys.argv

    state = load_state()
    seen = set(state.get("seen_ids", []))
    now = int(time.time())
    since = state.get("last_run_epoch", 0) or (now - FIRST_RUN_LOOKBACK_HOURS * 3600)
    since = max(0, since - OVERLAP_SECONDS)

    # 1) gather (wide net), dedup by id
    fetched, seen_this_run = {}, set()
    for q in QUERIES:
        try:
            for t in search(q, since):
                tid = str(t.get("id"))
                if tid and tid not in seen and tid not in seen_this_run:
                    fetched[tid] = t; seen_this_run.add(tid)
        except Exception as e:
            print(f"[search error] {q!r}: {e}", flush=True)
            raise  # Do not advance last_run_epoch past a failed search.
    print(f"[gather] {len(fetched)} new candidate tweets since {since}", flush=True)

    # 2) classify. Build a judge queue; resolve bare links along the way.
    to_main, to_review, judge_queue = [], [], []
    fetches = 0
    for tid, t in fetched.items():
        d, extra = structural(t)
        if d == "reject":
            continue
        if d == "accept":
            to_main.append((t, extra, None)); continue
        if d == "maybe":
            judge_queue.append((t, None, "judge")); continue
        if d in ("fetch", "fetch_x"):
            if fetches >= MAX_FETCH:
                to_review.append((t, ["fetch_cap"], None)); continue
            fetches += 1
            if d == "fetch":
                _, content = fetch_url_text(extra[0] if extra else "")
            else:
                content = fetch_x_native_text(t, extra[0] if extra else "")
            if content and (ETCHED_WORD_RE.search(content) or SOHU_WORD_RE.search(content)):
                judge_queue.append((t, content, "link"))
            else:
                to_review.append((t, ["unresolved_link"], None))   # couldn't read it -> review, never guess

    # judge most-promising first so a noise spike can't starve a real mention
    def _prio(item):
        t, content = item[0], item[1]
        foll = (t.get("author") or {}).get("followers") or 0
        return (1 if TECH_RE.search(content or t.get("text") or "") else 0, foll)
    judge_queue.sort(key=_prio, reverse=True)

    judged = 0
    for t, content, kind in judge_queue:
        if judged >= MAX_JUDGE_CALLS:
            to_review.append((t, ["cap_reached_unjudged"], None)); continue
        v = judge(t, content); judged += 1
        if v is None:
            to_review.append((t, ["judge_unavailable"], None)); continue
        conf = float(v.get("confidence", 0) or 0); rel = bool(v.get("relevant"))
        if conf < CONF_ACCEPT:
            to_review.append((t, ["uncertain"], v)); continue
        if not rel:
            continue                                   # we looked — it isn't Etched -> drop
        to_main.append((t, ["link_relevant" if kind == "link" else "judge_relevant"], v))

    print(f"[tier] main={len(to_main)}  review={len(to_review)}  judged={judged}  fetched_links={fetches}"
          f"{'  (JUDGE CAP HIT)' if judged >= MAX_JUDGE_CALLS else ''}", flush=True)

    # 3) deliver (oldest first)
    def keyf(x): return x[0].get("createdAt", "")
    if dry:
        def _show(title, rows):
            print(f"\n--- {title} ({len(rows)}) ---", flush=True)
            for t, reasons, v in sorted(rows, key=keyf):
                c = f" conf={v.get('confidence')}" if v else ""
                print(f"  @{(t.get('author') or {}).get('userName')}: "
                      f"{(t.get('text') or '')[:80]!r}  [{','.join(reasons)}]{c}", flush=True)
        _show("WOULD POST TO MAIN", to_main)
        _show("WOULD POST TO REVIEW", to_review)
    else:
        for t, reasons, v in sorted(to_main, key=keyf):
            try:
                fb, bl = build_msg(t, reasons, v, "main"); slack_webhook(SLACK_MAIN, fb, bl)
            except Exception as e: print(f"  [slack main error] {e}", flush=True)
        # start watching what we just posted; popular.py promotes the risers
        try:
            import popular
            popular.watch_tweets([t for t, _, _ in to_main])
        except Exception as e:
            print(f"  [popular watch error] {e}", flush=True)
        # review destination: threaded bot replies > separate webhook > held (never main)
        if to_review and SLACK_BOT_TOKEN and SLACK_REVIEW_CHANNEL:
            ts = review_anchor_ts(state)
            for t, reasons, v in sorted(to_review, key=keyf):
                try:
                    fb, bl = build_msg(t, reasons, v, "review"); slack_api(SLACK_BOT_TOKEN, SLACK_REVIEW_CHANNEL, fb, bl, thread_ts=ts)
                except Exception as e: print(f"  [slack review error] {e}", flush=True)
        elif to_review and SLACK_REVIEW_WEBHOOK:
            for t, reasons, v in sorted(to_review, key=keyf):
                try:
                    fb, bl = build_msg(t, reasons, v, "review"); slack_webhook(SLACK_REVIEW_WEBHOOK, fb, bl)
                except Exception as e: print(f"  [slack review error] {e}", flush=True)
        elif to_review:
            print(f"[review] {len(to_review)} item(s) held (no review destination configured; NOT sent to main)", flush=True)

    # 4) persist
    seen.update(fetched.keys())
    state["seen_ids"] = list(seen)
    state["last_run_epoch"] = now
    if not dry: save_state(state)
    print(f"[done] main={len(to_main)} review={len(to_review)}", flush=True)

if __name__ == "__main__":
    main()
