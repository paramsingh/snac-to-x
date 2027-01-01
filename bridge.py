#!/usr/bin/env python3
"""Cross-post new, original public snac notes to X. Python 3.10+, stdlib only."""
import argparse
from contextlib import closing
import base64
import datetime as dt
import email.utils
import fcntl
import getpass
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse as u
import urllib.request as r
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
API = "https://api.x.com/2"
SCOPES = "tweet.read tweet.write users.read offline.access"
REDIRECT = "http://localhost:8765/callback"
LIMIT = 4 * 1024 * 1024
URL = re.compile(r"https?://[^\s<>]+", re.I)
URL_LIKE = re.compile(r"https?://|www\.|(?<!\w)[\w-]+\.[\w-]{2,}", re.I)
MENTION = re.compile(r"(?<![\w@])@[\w.-]+")
LOG = logging.getLogger("snac-to-x")


class NoRedirect(r.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, *, headers=None, data=None):
    req = r.Request(url, data=data, headers={"User-Agent": "snac-to-x/1.0", **(headers or {})})
    with r.build_opener(NoRedirect()).open(req, timeout=20) as response:
        body = response.read(LIMIT + 1)
        if len(body) > LIMIT:
            raise ValueError("response too large")
        return body


def json_request(url, **kwargs):
    return json.loads(request(url, **kwargs))


def timestamp(value):
    res = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if res.tzinfo is None:
        raise ValueError("timestamp without timezone")
    return res.timestamp()


class Plain(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("script", "style", "figure", "svg"):
            self.hidden += 1
        if self.hidden:
            return
        if tag in ("br", "p", "div", "li", "h1", "h2", "h3", "h4", "blockquote", "pre"):
            self.parts.append("\n")
        if tag == "a":
            self.links.append((len(self.parts), attrs.get("href", "")))

    def handle_endtag(self, tag):
        if tag in ("script", "style", "figure", "svg") and self.hidden:
            self.hidden -= 1
            return
        if self.hidden:
            return
        if tag == "a" and self.links:
            start, href = self.links.pop()
            label = "".join(self.parts[start:]).strip()
            if href.startswith(("https://", "http://")) and href != label:
                self.parts.append(" " + href)
        if tag in ("p", "div", "li", "h1", "h2", "h3", "h4", "blockquote", "pre"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(html):
    parser = Plain()
    parser.feed(html)
    parser.close()
    result = "".join(parser.parts)
    result = re.sub(r"[ \t]+\n", "\n", result)
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


def weighted_length(text):
    # Conservative: all non-ASCII characters count as two; web URLs count as 23.
    def weight(s):
        return sum(1 if ord(c) < 128 else 2 for c in s)
    # Treat URLs conservatively as max(23, raw length); no dependence on t.co parsing.
    cursor = count = 0
    for match in URL.finditer(text):
        count += weight(text[cursor:match.start()]) + max(23, weight(match.group()))
        cursor = match.end()
    return count + weight(text[cursor:])


MAX_THREAD_PARTS = 3


def split_thread(text):
    """Split at whitespace, never through a URL or word; keep original internal formatting."""
    parts = []
    start = 0
    end = 0
    for word in re.finditer(r"\S+", text):
        if weighted_length(word.group()) > 280:
            return None
        if weighted_length(text[start:word.end()]) > 280:
            parts.append(text[start:end])
            if len(parts) >= MAX_THREAD_PARTS:
                return None
            start = word.start()
        end = word.end()
    if end > start:
        parts.append(text[start:end])
    return tuple(parts) if len(parts) <= MAX_THREAD_PARTS else None


def render(note):
    text = plain(note.get("content", ""))
    if MENTION.search(text) or any(t.get("type") == "Mention" for t in note.get("tag", [])):
        return None, "mention"
    attachments = bool(note.get("attachment"))
    if not text and not attachments:
        return None, "empty"
    if not attachments and weighted_length(text) <= 280:
        return text, "native"
    # Medium text posts become complete native threads. Essays link directly.
    link = note["id"]
    if weighted_length(link) > 260:
        return None, "permalink too long"
    if not attachments:
        parts = split_thread(text)
        return (parts, "thread") if parts else (link, "link")
    # Media still links to the source; do not upload attachments.
    words = text.split()
    prefix = []
    for word in words:
        candidate = " ".join(prefix + [word]) + "…\n\n" + link
        if weighted_length(candidate) > 280:
            break
        prefix.append(word)
    if prefix:
        body = " ".join(prefix)
        suffix = "…" if len(prefix) < len(words) else ""
        return body + suffix + "\n\n" + link, "excerpt"
    return link, "link"


def safe_note_id(actor, value):
    if not isinstance(value, str):
        return False
    root = u.urlsplit(actor)
    other = u.urlsplit(value)
    return (other.scheme == "https" and other.netloc == root.netloc
            and not other.query and not other.fragment
            and bool(re.fullmatch(re.escape(root.path.rstrip("/")) + r"/p/[0-9]+\.[0-9]+", other.path)))


def feed_ids(actor, feed, cutoff=None):
    root = u.urlsplit(actor)
    parsed = u.urlsplit(feed)
    if root.scheme != "https" or parsed.scheme != "https" or parsed.netloc != root.netloc:
        raise ValueError("actor and feed must be HTTPS on the same host")
    data = request(feed)
    if re.search(br"<!\s*(DOCTYPE|ENTITY)", data, re.I):
        raise ValueError("XML DTD not permitted")
    doc = ET.fromstring(data)
    if doc.tag != "rss":
        raise ValueError("expected RSS feed")
    ids = []
    for item in doc.findall("./channel/item"):
        ident = item.findtext("link")
        if not safe_note_id(actor, ident):
            continue
        if cutoff is not None:
            try:
                published = email.utils.parsedate_to_datetime(item.findtext("pubDate", "")).timestamp()
                if published <= cutoff:
                    continue
            except (TypeError, ValueError, OverflowError):
                pass  # Verify authoritative ActivityPub time instead.
        ids.append(ident)
    return list(dict.fromkeys(ids))


def eligible(note, actor, ident):
    if not isinstance(note, dict) or note.get("type") != "Note":
        return False
    return (note.get("id") == ident and note.get("attributedTo") == actor
            and (note.get("to") == PUBLIC or
                 isinstance(note.get("to"), list) and PUBLIC in note["to"])
            and not note.get("inReplyTo")
            and not note.get("sensitive") and not note.get("summary")
            and not note.get("poll") and not note.get("oneOf") and not note.get("anyOf"))


def collect(actor, feed, cutoff=None, seen=()):
    notes = []
    skipped = 0
    for ident in feed_ids(actor, feed, cutoff):
        if ident in seen:
            skipped += 1
            continue
        note = json_request(ident, headers={"Accept":"application/activity+json"})
        if not eligible(note, actor, ident):
            skipped += 1
            continue
        published = timestamp(note["published"])
        if cutoff is not None and published <= cutoff:
            skipped += 1
            continue
        if published > time.time() + 300:
            skipped += 1
            continue
        text, kind = render(note)
        if text is None:
            skipped += 1
            continue
        notes.append((published, ident, text, kind))
    return sorted(notes), skipped


def save_private(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def token_call(client_id, client_secret, fields):
    headers = {"Content-Type":"application/x-www-form-urlencoded"}
    if client_secret:
        encoded = base64.b64encode((client_id + ":" + client_secret).encode()).decode()
        headers["Authorization"] = "Basic " + encoded
    else:
        fields = {**fields, "client_id":client_id}
    obj = json_request(API + "/oauth2/token", headers=headers, data=u.urlencode(fields).encode())
    if not obj.get("access_token") or not obj.get("refresh_token"):
        raise ValueError("X did not return usable tokens; check offline.access")
    return {"access_token":obj["access_token"], "refresh_token":obj["refresh_token"],
            "expires_at":time.time()+int(obj["expires_in"]), "client_id":client_id,
            "client_secret":client_secret}


def authorize(args):
    # Public native client by default; secrets never appear in argv, logs, or repository.
    client_id = input("OAuth 2.0 Client ID: ").strip()
    client_secret = getpass.getpass("OAuth 2.0 client secret (blank for native public client): ")
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(32)
    url = "https://x.com/i/oauth2/authorize?" + u.urlencode({
        "response_type":"code", "client_id":client_id, "redirect_uri":REDIRECT,
        "scope":SCOPES, "state":state, "code_challenge":challenge, "code_challenge_method":"S256"})
    print("Open this link in your own browser, sign in and grant permissions:\n" + url, flush=True)
    print("After redirect to localhost (a blank/error page is normal), copy the entire browser URL.")
    callback = getpass.getpass("Paste the callback URL here (hidden input): ").strip()
    parsed = u.urlsplit(callback)
    if (parsed.scheme, parsed.netloc, parsed.path) != ("http", "localhost:8765", "/callback"):
        raise ValueError("callback URI mismatch")
    params = u.parse_qs(parsed.query)
    if params.get("state") != [state] or len(params.get("code", [])) != 1:
        raise ValueError("authorization rejected or state mismatch")
    token = token_call(client_id, client_secret, {
        "grant_type":"authorization_code", "code":params["code"][0],
        "redirect_uri":REDIRECT, "code_verifier":verifier})
    who = json_request(API + "/users/me", headers={"Authorization":"Bearer "+token["access_token"]})["data"]
    if who["username"].casefold() != args.username.casefold().lstrip("@"):
        raise ValueError("connected X account does not match configured username")
    token["username"] = who["username"]
    save_private(args.state / "tokens.json", token)
    print("Authorized the expected X account. Posting remains disabled until arm.")


def access_token(args):
    path = args.state / "tokens.json"
    token = json.loads(path.read_text())
    if token["username"].casefold() != args.username.casefold().lstrip("@"):
        raise ValueError("token account mismatch")
    if token["expires_at"] <= time.time() + 120:
        updated = token_call(token["client_id"], token["client_secret"], {
            "grant_type":"refresh_token", "refresh_token":token["refresh_token"]})
        updated["username"] = token["username"]
        save_private(path, updated)
        token = updated
    return token["access_token"]


def db_open(state):
    conn = sqlite3.connect(state / "bridge.sqlite3")
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("""CREATE TABLE IF NOT EXISTS attempts
        (note_id TEXT PRIMARY KEY, attempted_at REAL NOT NULL, cost_cents REAL NOT NULL,
         status TEXT NOT NULL, x_id TEXT)""")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(attempts)")}
    if "post_count" not in columns:
        conn.execute("ALTER TABLE attempts ADD COLUMN post_count INTEGER NOT NULL DEFAULT 1")
    if "thread_ids" not in columns:
        conn.execute("ALTER TABLE attempts ADD COLUMN thread_ids TEXT NOT NULL DEFAULT '[]'")
    conn.commit()
    return conn


def setting(db, key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def arm(args, db):
    if not (args.state / "tokens.json").is_file():
        raise ValueError("authorize first")
    if setting(db, "cutoff") is not None:
        raise ValueError("already initialized; do not reset the cutoff")
    db.execute("INSERT INTO settings VALUES ('cutoff', ?)", (str(time.time()),))
    db.execute("INSERT INTO settings VALUES ('actor', ?)", (args.actor,))
    db.execute("INSERT INTO settings VALUES ('username', ?)", (args.username.casefold().lstrip("@"),))
    db.commit()
    print("Initialized start time. Only posts published after this moment can be mirrored.")


def cost(text):
    # Current published pricing, not a guarantee: conservatively charge URL-like text.
    return 20.0 if URL_LIKE.search(text) else 1.5


def post(token, text, reply_to=None):
    body = {"text": text}
    if reply_to is not None:
        body["reply"] = {"in_reply_to_tweet_id": reply_to}
    obj = json_request(API + "/tweets", headers={
        "Authorization":"Bearer "+token, "Content-Type":"application/json"},
        data=json.dumps(body, ensure_ascii=False).encode())
    return str(obj["data"]["id"])


def run_live(args, db):
    cutoff = setting(db, "cutoff")
    if cutoff is None:
        raise ValueError("not armed; run arm explicitly first")
    if (setting(db, "actor") != args.actor or
            setting(db, "username") != args.username.casefold().lstrip("@")):
        raise ValueError("configuration changed since arming")
    if db.execute("SELECT 1 FROM attempts WHERE status='pending' LIMIT 1").fetchone():
        raise ValueError("unresolved prior attempt; inspect X manually and resolve")
    seen = {row[0] for row in db.execute("SELECT note_id FROM attempts")}
    notes, skipped = collect(args.actor, args.feed, float(cutoff), seen)
    now = dt.datetime.now(dt.timezone.utc)
    start_month = now.replace(day=1,hour=0,minute=0,second=0,microsecond=0).timestamp()
    start_day = now.replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
    spent = db.execute("SELECT COALESCE(SUM(cost_cents),0) FROM attempts WHERE attempted_at>=?",
                       (start_month,)).fetchone()[0]
    count = db.execute("SELECT COALESCE(SUM(post_count),0) FROM attempts WHERE attempted_at>=?", (start_day,)).fetchone()[0]
    sent = 0
    for _, ident, text, _ in notes:
        if db.execute("SELECT 1 FROM attempts WHERE note_id=?", (ident,)).fetchone():
            continue
        parts = (text,) if isinstance(text, str) else text
        if len(parts) > args.daily_max:
            parts = (ident,)  # Custom daily cap too low for a complete thread.
        estimate = sum(cost(part) for part in parts)
        if spent + estimate > args.monthly_cap_cents or count + len(parts) > args.daily_max:
            LOG.warning("local posting cap reached; not posting further")
            break
        token = access_token(args)
        # Reserve the entire thread before its first write. Any partial or uncertain
        # outcome stays pending, with all confirmed IDs saved, and cannot auto-retry.
        db.execute("""INSERT INTO attempts
            (note_id, attempted_at, cost_cents, status, x_id, post_count)
            VALUES (?, ?, ?, 'pending', NULL, ?)""",
            (ident, time.time(), estimate, len(parts)))
        db.commit()
        ids = []
        try:
            for part in parts:
                xid = post(token, part, reply_to=ids[-1]) if ids else post(token, part)
                ids.append(xid)
                db.execute("UPDATE attempts SET x_id=?,thread_ids=? WHERE note_id=?",
                           (ids[0], json.dumps(ids), ident))
                db.commit()
        except Exception:
            LOG.error("Post/thread outcome unresolved; posting paused until operator checks the account")
            raise
        db.execute("UPDATE attempts SET status='posted' WHERE note_id=?", (ident,))
        db.commit()
        spent += estimate
        count += len(parts)
        sent += len(parts)
    LOG.info("Live check: %d posted, %d candidates, %d skipped", sent, len(notes), skipped)


def resolve(args, db):
    if args.status == "posted" and not re.fullmatch(r"\d+", args.x_id or ""):
        raise ValueError("posted status needs a valid X post ID")
    row = db.execute("UPDATE attempts SET status=?, x_id=? WHERE note_id=? AND status='pending'",
                     (args.status, args.x_id, args.note_id))
    db.commit()
    if row.rowcount != 1:
        raise ValueError("no pending record for this note")


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--actor", required=True)
    p.add_argument("--feed", required=True)
    p.add_argument("--state", type=Path, required=True)
    p.add_argument("--username", required=True)
    p.add_argument("--monthly-cap-cents", type=int, default=500)
    p.add_argument("--daily-max", type=int, default=3)
    sub = p.add_subparsers(dest="command", required=True)
    preview = sub.add_parser("preview")
    preview.add_argument("--show-text", action="store_true")
    sub.add_parser("authorize")
    sub.add_parser("arm")
    sub.add_parser("live")
    sub.add_parser("status")
    fix = sub.add_parser("resolve")
    fix.add_argument("note_id")
    fix.add_argument("status", choices=["posted", "skipped"])
    fix.add_argument("--x-id")
    args = p.parse_args()
    if args.monthly_cap_cents < 0 or args.daily_max < 1:
        p.error("invalid posting cap")
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (args.state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(db_open(args.state)) as db:
            if args.command == "preview":
                notes, skipped = collect(args.actor, args.feed)
                for _, ident, text, kind in notes:
                    if args.show_text:
                        parts = (text,) if isinstance(text, str) else text
                        print(f"{kind}: {sum(cost(part) for part in parts):g} cents | {ident}")
                        for part in parts:
                            print(part + "\n")
                LOG.info("Dry run only: %d eligible previews, %d skipped; no X requests", len(notes), skipped)
            elif args.command == "authorize":
                authorize(args)
            elif args.command == "arm":
                arm(args, db)
            elif args.command == "live":
                run_live(args, db)
            elif args.command == "status":
                print("Armed:", setting(db, "cutoff") is not None)
                print("Authorized:", (args.state / "tokens.json").is_file())
                for row in db.execute("SELECT note_id, status, x_id, post_count, thread_ids FROM attempts ORDER BY attempted_at"):
                    print(*row)
            elif args.command == "resolve":
                resolve(args, db)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as exc:
        # Never print server bodies, authorization codes or token-bearing URLs.
        LOG.error("HTTP error %d; check service/configuration", exc.code)
        sys.exit(1)
    except Exception as exc:
        # Do not log arbitrary exception values that could include secrets.
        LOG.error("Failed (%s); inspect service/configuration or use status", type(exc).__name__)
        sys.exit(1)
