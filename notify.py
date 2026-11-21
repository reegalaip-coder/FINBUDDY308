"""
FinBuddy Telegram helper, shared by agent.py (daily) and alerts.py (hourly).

* Anyone who presses Start on the bot is added to state/subscribers.json.
  /stop removes them. Everyone on the list gets every update, and you
  (TELEGRAM_CHAT_ID) always get it too.
* A GitHub Action cannot listen for messages, so every run asks Telegram for new
  messages (getUpdates). New subscribers are therefore picked up on the next run
  (the hourly job, so within about an hour).
* Keep the repo PRIVATE: subscribers.json holds people's Telegram chat IDs.

Information only, not financial advice.
"""
import os, json, time, requests

STATE_FILE = "state/subscribers.json"
LIMIT = 3800  # Telegram's hard limit is 4096 characters per message
DISCLAIMER = "Information only, not financial advice."
WELCOME = (
    "You're subscribed to FinBuddy.\n"
    "You'll get a daily watchlist update and alerts when something moves a lot.\n"
    "New subscribers are added within about an hour.\n"
    "Send /stop at any time to unsubscribe.\n\n" + DISCLAIMER
)


def require_env(*names):
    missing = [n for n in names if not os.environ.get(n, "").strip()]
    if missing:
        raise SystemExit("Missing required secrets/env vars: " + ", ".join(missing))


def api(method, params=None):
    """Call the Telegram Bot API. Never prints the URL (it contains the bot token)."""
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/{method}"
    try:
        return requests.post(url, data=params or {}, timeout=30)
    except requests.RequestException as e:
        print(f"Telegram {method}: network error ({type(e).__name__})", flush=True)
        return None


# ---------- subscriber list ----------

def _load():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
        return {"offset": int(s.get("offset", 0)), "subscribers": list(s.get("subscribers", []))}
    except Exception:
        return {"offset": 0, "subscribers": []}


def _save(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def sync():
    """Read new messages sent to the bot: /start subscribes, /stop unsubscribes."""
    state = _load()
    r = api("getUpdates", {"offset": state["offset"], "timeout": 0,
                           "allowed_updates": json.dumps(["message"])})
    if r is None:
        return state
    if r.status_code == 409:
        print("getUpdates conflict: the bot has a webhook set. Call deleteWebhook "
              "(open https://api.telegram.org/bot<TOKEN>/deleteWebhook once).", flush=True)
        return state
    if not r.ok:
        print(f"getUpdates failed: {r.status_code}", flush=True)
        return state

    subs = set(state["subscribers"])
    for u in r.json().get("result", []):
        state["offset"] = max(state["offset"], u["update_id"] + 1)
        msg = u.get("message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type") != "private":
            continue
        cid = chat.get("id")
        words = (msg.get("text") or "").strip().lower().split()
        cmd = words[0].split("@")[0] if words else ""
        if cmd == "/start":
            subs.add(cid)
            api("sendMessage", {"chat_id": cid, "text": WELCOME})
            print(f"Subscribed {cid}", flush=True)
        elif cmd == "/stop":
            subs.discard(cid)
            api("sendMessage", {"chat_id": cid, "text": "You're unsubscribed. Send /start to join again."})
            print(f"Unsubscribed {cid}", flush=True)
    state["subscribers"] = sorted(subs)
    _save(state)
    return state


# ---------- sending ----------

def chunk_text(text, limit=LIMIT):
    """Split on blank lines; a single over-long block is split on line breaks."""
    chunks, cur = [], ""
    for part in text.split("\n\n"):
        while len(part) > limit:
            cut = part.rfind("\n", 0, limit)
            cut = cut if cut > 0 else limit
            piece, part = part[:cut], part[cut:].lstrip("\n")
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(piece)
        if cur and len(cur) + len(part) + 2 > limit:
            chunks.append(cur)
            cur = part
        else:
            cur = f"{cur}\n\n{part}" if cur else part
    if cur:
        chunks.append(cur)
    return chunks


def _send_one(cid, text):
    """Returns 'ok', 'blocked' (user blocked the bot / chat gone) or 'error'."""
    for attempt in range(3):
        r = api("sendMessage", {"chat_id": cid, "text": text})
        if r is None:
            time.sleep(2 * (attempt + 1))
            continue
        if r.ok:
            return "ok"
        try:
            info = r.json()
        except ValueError:
            info = {}
        desc = info.get("description", "")
        if r.status_code == 429:  # sending too fast: wait as Telegram asks
            time.sleep(min(int(info.get("parameters", {}).get("retry_after", 3)), 30) + 1)
            continue
        print(f"Telegram sendMessage to {cid}: {r.status_code} {desc}", flush=True)
        if r.status_code == 403 or (r.status_code == 400 and "chat not found" in desc.lower()):
            return "blocked"
        return "error"
    return "error"


def broadcast(text, owner_only=False):
    """Send text to you and every subscriber (or only to you if owner_only).
    Raises if nobody at all could be reached, so the workflow shows a failure."""
    state = sync()
    raw = os.environ["TELEGRAM_CHAT_ID"].strip()
    try:
        owner = int(raw)
    except ValueError:
        owner = raw  # e.g. @channelname
    recipients = [owner]
    if not owner_only:
        recipients += [c for c in state["subscribers"] if c != owner]

    chunks = chunk_text(text + "\n\n" + DISCLAIMER)
    delivered, dropped = 0, set()
    for cid in recipients:
        result = "ok"
        for c in chunks:
            result = _send_one(cid, c)
            if result != "ok":
                break
            time.sleep(0.05)
        if result == "ok":
            delivered += 1
        elif result == "blocked" and cid != owner:
            dropped.add(cid)
        elif cid == owner:
            print("Could not deliver to you (owner). Open your bot in Telegram and press Start, "
                  "and check TELEGRAM_CHAT_ID.", flush=True)

    if dropped:
        state["subscribers"] = [c for c in state["subscribers"] if c not in dropped]
        _save(state)
        print(f"Removed {len(dropped)} subscriber(s) who blocked the bot.", flush=True)
    print(f"Sent to {delivered} of {len(recipients)} recipient(s).", flush=True)
    if delivered == 0:
        raise RuntimeError("Telegram message could not be delivered to anyone")
    return delivered
