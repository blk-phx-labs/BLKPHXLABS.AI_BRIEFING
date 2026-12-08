"""
Instagram posting for LabMind: one Reel a week on @blkphxlabs, only after Fabian approves it.

Flow:
  1. Thursday's run calls stage_post(): the caption and the video's MD5 go to the working bucket,
     and the Discord Reel message gets a signed "Post it" link (expires after APPROVAL_HOURS).
  2. The link opens approve_post() (main.py), a separate HTTP function. GET shows a confirm page;
     only the button's POST publishes, so Discord's link preview can never post by itself.
  3. publish_reel() creates a REELS container from the public latest_briefing.mp4, waits until
     Instagram has processed it, then publishes. A marker blob makes each date post at most once.

Token: a system-user token (never expires) from the BLK PHX LABS Publisher app, in Secret Manager
as labmind-instagram-token-blkphxlabs. It is never logged.
"""

import hashlib
import hmac
import json
import time
from typing import Optional, Tuple

import httpx

GRAPH          = "https://graph.facebook.com/v23.0"
IG_USER_ID     = "17841465668006877"          # @blkphxlabs
IG_USERNAME    = "blkphxlabs"
COLLABORATORS  = ["spamzy4l"]                 # invited as collaborator; falls back to none if refused
STAGE_PREFIX   = "instagram/pending/"         # working bucket, private
POSTED_PREFIX  = "instagram/posted/"
APPROVAL_HOURS = 48
POST_WEEKDAY   = 3                            # Thursday (Monday = 0), America/New_York

_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)


# ---------- signing ----------

def sign(key: str, date: str, expires: int) -> str:
    msg = f"{date}|{expires}".encode()
    return hmac.new(key.encode(), msg, hashlib.sha256).hexdigest()


def check_signature(key: str, date: str, expires: str, sig: str, now: Optional[float] = None) -> str:
    """Returns '' when the link is valid, otherwise the reason it is not."""
    try:
        exp = int(expires)
    except (TypeError, ValueError):
        return "malformed link"
    if not hmac.compare_digest(sign(key, date, exp), str(sig or "")):
        return "bad signature"
    if (now or time.time()) > exp:
        return "link expired"
    return ""


def approve_link(base_url: str, key: str, date: str, now: Optional[float] = None) -> Tuple[str, int]:
    expires = int((now or time.time()) + APPROVAL_HOURS * 3600)
    return f"{base_url}?d={date}&e={expires}&s={sign(key, date, expires)}", expires


# ---------- staging (called from the Thursday run) ----------

def stage_post(bucket, date: str, caption: str, video_md5: str):
    """Saves what the approve step needs. video_md5 is the public blob's md5_hash (base64)."""
    bucket.blob(f"{STAGE_PREFIX}{date}.json").upload_from_string(
        json.dumps({"date": date, "caption": caption, "video_md5": video_md5,
                    "staged_at": int(time.time())}),
        content_type="application/json")


def load_staged(bucket, date: str) -> Optional[dict]:
    blob = bucket.blob(f"{STAGE_PREFIX}{date}.json")
    if not blob.exists():
        return None
    return json.loads(blob.download_as_string())


def claim(bucket, date: str) -> bool:
    """Creates the posted-marker only if it does not exist yet. False means already claimed."""
    from google.api_core.exceptions import PreconditionFailed
    try:
        bucket.blob(f"{POSTED_PREFIX}{date}.json").upload_from_string(
            json.dumps({"date": date, "state": "publishing", "at": int(time.time())}),
            content_type="application/json", if_generation_match=0)
        return True
    except PreconditionFailed:
        return False


def record(bucket, date: str, result: dict):
    bucket.blob(f"{POSTED_PREFIX}{date}.json").upload_from_string(
        json.dumps({"date": date, "at": int(time.time()), **result}), content_type="application/json")


def release(bucket, date: str):
    """Drops the marker after a failed publish so the same link can be tried again."""
    try:
        bucket.blob(f"{POSTED_PREFIX}{date}.json").delete()
    except Exception:
        pass


# ---------- Graph API ----------

def _graph(method: str, path: str, token: str, **params) -> dict:
    resp = httpx.request(method, f"{GRAPH}/{path}", params=params,
                         headers={"Authorization": f"Bearer {token}"}, timeout=_TIMEOUT)
    try:
        body = resp.json()
    except ValueError:
        body = {"error": {"message": resp.text[:300]}}
    if resp.status_code >= 400 or "error" in body:
        msg = (body.get("error") or {}).get("message", f"HTTP {resp.status_code}")
        raise RuntimeError(f"Graph {path.split('/')[-1] or path}: {msg}")
    return body


def create_container(token: str, video_url: str, caption: str, collaborators=None) -> str:
    params = {"media_type": "REELS", "video_url": video_url, "caption": caption,
              "share_to_feed": "true"}
    if collaborators:
        params["collaborators"] = json.dumps(collaborators)
    return _graph("POST", f"{IG_USER_ID}/media", token, **params)["id"]


def wait_until_ready(token: str, container_id: str, timeout_s: int = 240, every_s: int = 5) -> str:
    """Polls the container until Instagram has processed the video. Returns the final status_code."""
    deadline = time.time() + timeout_s
    status = "IN_PROGRESS"
    while time.time() < deadline:
        status = _graph("GET", container_id, token, fields="status_code").get("status_code", "")
        if status in ("FINISHED", "ERROR", "EXPIRED"):
            return status
        time.sleep(every_s)
    return status


def publish_reel(token: str, video_url: str, caption: str, dry_run: bool = False) -> dict:
    """Creates, waits for and (unless dry_run) publishes a Reel. Returns {'id', 'permalink', ...}."""
    try:
        container = create_container(token, video_url, caption, COLLABORATORS)
        collab = True
    except RuntimeError as e:
        # Collaborator invites can be refused (account private, limits); post without rather than fail.
        print(f"[INSTAGRAM] Collaborator rejected ({e}); retrying without")
        container = create_container(token, video_url, caption)
        collab = False
    status = wait_until_ready(token, container)
    if status != "FINISHED":
        raise RuntimeError(f"Instagram did not finish processing the video (status {status})")
    if dry_run:
        return {"dry_run": True, "container": container, "collaborator": collab}
    media_id = _graph("POST", f"{IG_USER_ID}/media_publish", token, creation_id=container)["id"]
    permalink = _graph("GET", media_id, token, fields="permalink").get("permalink", "")
    return {"id": media_id, "permalink": permalink, "collaborator": collab}
