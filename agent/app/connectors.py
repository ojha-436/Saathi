"""Connected apps. Phase 2 ships Google (Calendar + Gmail, read-only); Microsoft Graph and Zoom plug into the same shape.

Security model
- OAuth runs server-side with a one-time `state` nonce; the browser never sees Google tokens. The connection is saved only
  when the browser that comes back from Google finishes it signed in as the same Saathi user who started it.
- Refresh tokens are envelope-encrypted with Cloud KMS (asia-south1) and stored in `connections`, which security rules
  keep server-only. Access tokens live only in memory for one sync.
- Everything synced is personal: calendar events and emails are readable and searchable only by the person who
  connected them (`members=[uid]` on search chunks). Email text is treated as data, never as instructions.
- Disconnect revokes at Google and deletes the connection, synced items and their search index.
"""
import base64
import hmac
import html
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException
from fastapi.responses import RedirectResponse
from google.cloud import kms
from pydantic import BaseModel

from . import ai
from .config import CRON_SECRET, GOOGLE_OAUTH_CLIENT, KMS_KEY, PUBLIC_API_URL, TZ, WEB_URL
from .firebase import audit, current_user, db, FieldFilter, user_profile

router = APIRouter(prefix="/api/connectors")
log = logging.getLogger("saathi.connectors")

SCOPES = {
    "calendar": "https://www.googleapis.com/auth/calendar.readonly",
    "gmail": "https://www.googleapis.com/auth/gmail.readonly",
    "drive": "https://www.googleapis.com/auth/drive.readonly",
}
BASE_SCOPES = ["openid", "email"]
MAX_EMAILS_PER_SYNC = 30
MAX_DRIVE_FILES = 60
DRIVE_TEXT_EXPORT = {  # Google-native files Saathi reads as text
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.presentation": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
}
DRIVE_TEXT_DOWNLOAD = {"text/plain", "text/csv", "text/markdown"}


def _set_connected(uid: str, services: list[str]) -> None:
    """Private list the web app uses to show Gmail / Calendar / Drive in the left rail."""
    ref = db.collection("user_settings").document(uid)
    if ref.get().exists:
        ref.update({"connected": services})
    else:
        ref.set({"org_id": user_profile(uid)["org_id"], "connected": services})


def _client() -> dict:
    if not GOOGLE_OAUTH_CLIENT:
        raise HTTPException(503, "Google connection isn't configured yet. Ask your admin.")
    c = json.loads(GOOGLE_OAUTH_CLIENT)
    return c.get("web") or c


def _redirect_uri() -> str:
    return f"{PUBLIC_API_URL}/api/connectors/google/callback"


_kms: kms.KeyManagementServiceClient | None = None


def _kms_client() -> kms.KeyManagementServiceClient:
    global _kms
    if _kms is None:
        _kms = kms.KeyManagementServiceClient()
    return _kms


def _encrypt(plain: str) -> str:
    r = _kms_client().encrypt(request={"name": KMS_KEY, "plaintext": plain.encode()})
    return base64.b64encode(r.ciphertext).decode()


def _decrypt(cipher: str) -> str:
    r = _kms_client().decrypt(request={"name": KMS_KEY, "ciphertext": base64.b64decode(cipher)})
    return r.plaintext.decode()


def _google_allowed(user: dict) -> bool:
    org = db.collection("orgs").document(user["org_id"]).get().to_dict() or {}
    return (org.get("settings") or {}).get("integrations_google", True)


# ---------------- connect / callback / disconnect ----------------

class StartIn(BaseModel):
    services: list[str] = ["calendar", "gmail"]


@router.get("")
def list_connections(user=Depends(current_user)):
    rows = []
    for s in db.collection("connections").where(filter=FieldFilter("uid", "==", user["uid"])).stream():
        d = s.to_dict()
        rows.append({"provider": d["provider"], "email": d.get("email"), "services": d.get("services", []), "status": d.get("status"),
                     "error": d.get("error"), "last_sync": d["last_sync"].isoformat() if d.get("last_sync") else None,
                     "stats": d.get("stats", {}), "demo": d.get("status") == "demo"})
    return {"connections": rows, "available": {"google": bool(GOOGLE_OAUTH_CLIENT) and _google_allowed(user)}}


DEMO_SHARED = ("Demo logins are shared by everyone trying Saathi, so they can't connect a real Google account (others would see "
               "your email). They show sample Gmail, Calendar and Drive data instead; connect Google in your own workspace.")


def _is_demo(user: dict) -> bool:
    return (user.get("email") or "").endswith("@saathi.demo")


@router.post("/google/start")
def start(body: StartIn, user=Depends(current_user)):
    if user.get("org_role") == "guest":
        raise HTTPException(403, "Guests can't connect apps")
    if _is_demo(user):
        raise HTTPException(403, DEMO_SHARED)
    if not _google_allowed(user):
        raise HTTPException(403, "Your workspace admin has turned off Google connections")
    services = [s for s in dict.fromkeys(body.services) if s in SCOPES]
    if not services:
        raise HTTPException(400, "Pick Calendar, Gmail or both")
    c = _client()
    state = secrets.token_urlsafe(24)
    db.collection("oauth_states").document(state).set({"uid": user["uid"], "services": services, "ts": datetime.now(TZ)})
    params = {
        "client_id": c["client_id"], "redirect_uri": _redirect_uri(), "response_type": "code", "access_type": "offline",
        "prompt": "consent", "include_granted_scopes": "true", "state": state, "login_hint": user["email"],
        "scope": " ".join(BASE_SCOPES + [SCOPES[s] for s in services]),
    }
    return {"url": "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)}


def _back(status: str, detail: str = "", complete: str = "") -> RedirectResponse:
    q = urlencode({"connected": "google", "status": status, **({"detail": detail[:120]} if detail else {}), **({"complete": complete} if complete else {})})
    return RedirectResponse(f"{WEB_URL}/app?{q}", status_code=302)


@router.get("/google/callback")
def callback(state: str = "", code: str = "", error: str = ""):
    ref = db.collection("oauth_states").document(state or "-")
    snap = ref.get()
    if not state or not snap.exists:
        return _back("error", "This sign-in link has expired. Try connecting again.")
    st = snap.to_dict()
    ref.delete()  # one-time use
    if datetime.now(TZ) - st["ts"] > timedelta(minutes=10):
        return _back("error", "This sign-in link has expired. Try connecting again.")
    if error or not code:
        return _back("cancelled")
    # Nothing is saved yet. The browser that came back finishes the connection with its own Saathi sign-in (complete()),
    # and only if that is the person who started it: otherwise anyone could send their connect link to a colleague and
    # receive the colleague's Gmail, Calendar and Drive.
    done = secrets.token_urlsafe(24)
    db.collection("oauth_pending").document(done).set({"uid": st["uid"], "services": st.get("services", []), "code": code, "ts": datetime.now(TZ)})
    return _back("pending", complete=done)


class CompleteIn(BaseModel):
    id: str


@router.post("/google/complete")
def complete(body: CompleteIn, bg: BackgroundTasks, user=Depends(current_user)):
    """Second half of the callback, called by the web app with the signed-in user's token."""
    expired = "This sign-in link has expired. Try connecting again."
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", body.id):
        raise HTTPException(410, expired)
    ref = db.collection("oauth_pending").document(body.id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(410, expired)
    st = snap.to_dict()
    ref.delete()  # one-time use
    if st["uid"] != user["uid"]:
        audit(user, "connector.rejected", "google", reason="started by another account")
        raise HTTPException(403, "This Google sign-in was started from a different Saathi account. Connect Google again from your own account.")
    if datetime.now(TZ) - st["ts"] > timedelta(minutes=10):
        raise HTTPException(410, expired)
    if user.get("org_role") == "guest":
        raise HTTPException(403, "Guests can't connect apps")
    if _is_demo(user):
        raise HTTPException(403, DEMO_SHARED)
    if not _google_allowed(user):
        raise HTTPException(403, "Your workspace admin has turned off Google connections")
    c = _client()
    tok = requests.post("https://oauth2.googleapis.com/token", timeout=20, data={
        "code": st["code"], "client_id": c["client_id"], "client_secret": c["client_secret"], "redirect_uri": _redirect_uri(), "grant_type": "authorization_code",
    }).json()
    if "access_token" not in tok:
        log.warning("google token exchange failed: %s", tok.get("error"))
        raise HTTPException(502, "Google didn't accept the sign-in. Try again.")
    granted = set((tok.get("scope") or "").split())
    # include_granted_scopes=true: the token covers everything granted before, so adding Drive keeps Calendar/Gmail
    services = [s for s in SCOPES if SCOPES[s] in granted]
    if not services:
        raise HTTPException(400, "No permissions were granted. Tick Calendar and/or Gmail on Google's screen.")
    info = requests.get("https://openidconnect.googleapis.com/v1/userinfo", timeout=20, headers={"Authorization": f"Bearer {tok['access_token']}"}).json()
    uid = user["uid"]
    old = db.collection("connections").document(f"{uid}_google").get().to_dict() or {}
    # The stored refresh token (and sync position) carry over only when it is the same Google account reconnecting
    same = old.get("sub") == info.get("sub") if old.get("sub") else (old.get("email") or "").lower() == (info.get("email") or "").lower()
    refresh = tok.get("refresh_token") or (same and old.get("enc_refresh") and _decrypt(old["enc_refresh"]))
    if not refresh:
        raise HTTPException(400, "Google didn't return offline access. Remove Saathi at myaccount.google.com/permissions and connect again.")
    db.collection("connections").document(f"{uid}_google").set({
        "uid": uid, "org_id": user["org_id"], "provider": "google", "email": info.get("email", ""), "sub": info.get("sub", ""), "services": services,
        "enc_refresh": _encrypt(refresh), "status": "active", "error": None, "created_at": old.get("created_at") or datetime.now(TZ),
        "last_sync": None, "cursor": old.get("cursor", {}) if same else {}, "stats": {},
    })
    _set_connected(uid, services)
    audit(user, "connector.connected", "google", services=services, account=info.get("email", ""))
    bg.add_task(sync_user, uid, {"access_token": tok["access_token"]})
    return {"ok": True, "services": services}


@router.post("/google/disconnect")
def disconnect(user=Depends(current_user)):
    if _is_demo(user):
        raise HTTPException(403, "This is sample data for the shared demo login; it stays so everyone trying Saathi sees the same demo.")
    disconnect_user(user["uid"])
    audit(user, "connector.disconnected", "google")
    return {"ok": True}


def disconnect_user(uid: str) -> None:
    ref = db.collection("connections").document(f"{uid}_google")
    d = ref.get().to_dict() or {}
    if d.get("enc_refresh"):
        try:
            requests.post("https://oauth2.googleapis.com/revoke", params={"token": _decrypt(d["enc_refresh"])}, timeout=10)
        except Exception:
            log.warning("google revoke failed for %s", uid)
    ref.delete()
    for col in ("external_items", "events"):
        for s in db.collection(col).where(filter=FieldFilter("uid", "==", uid)).stream():
            s.reference.delete()
    for cid in (f"mail_{uid}", f"drive_{uid}"):
        from . import archive

        archive.delete_chunks(chat_id=cid)
        for s in db.collection("chunks").where(filter=FieldFilter("chat_id", "==", cid)).stream():
            s.reference.delete()
    db.collection("users").document(uid).update({"calendar_busy": []})
    _set_connected(uid, [])


@router.post("/google/sync")
def sync_now(bg: BackgroundTasks, user=Depends(current_user)):
    snap = db.collection("connections").document(f"{user['uid']}_google").get()
    if not snap.exists:
        raise HTTPException(404, "Google isn't connected")
    if snap.to_dict().get("status") == "demo":
        return {"ok": True, "demo": True}  # sample data: nothing to fetch
    bg.add_task(sync_user, user["uid"])
    return {"ok": True}


@router.post("/cron/sync")
def cron_sync(bg: BackgroundTasks, x_cron_secret: str = Header(default="")):
    """Cloud Scheduler, every 10 minutes."""
    if (os.getenv("K_SERVICE") and CRON_SECRET == "dev-cron-secret") or not hmac.compare_digest(x_cron_secret, CRON_SECRET):
        raise HTTPException(403, "Forbidden")
    uids = [s.get("uid") for s in db.collection("connections").where(filter=FieldFilter("status", "==", "active")).stream()]
    for uid in uids:
        bg.add_task(sync_user, uid)
    from .plantdata import refresh

    bg.add_task(refresh, True)
    return {"queued": len(uids)}


# ---------------- sync ----------------

def _access_token(conn: dict) -> str:
    c = _client()
    r = requests.post("https://oauth2.googleapis.com/token", timeout=20, data={
        "client_id": c["client_id"], "client_secret": c["client_secret"], "refresh_token": _decrypt(conn["enc_refresh"]), "grant_type": "refresh_token",
    }).json()
    if "access_token" not in r:
        raise PermissionError(r.get("error_description") or r.get("error") or "token refresh failed")
    return r["access_token"]


def sync_user(uid: str, fresh: dict | None = None) -> None:
    ref = db.collection("connections").document(f"{uid}_google")
    conn = ref.get().to_dict()
    if not conn or conn.get("status") == "demo":
        return
    user = user_profile(uid)
    if user["deactivated"]:
        return
    try:
        token = (fresh or {}).get("access_token") or _access_token(conn)
    except PermissionError as e:
        ref.update({"status": "needs_reauth", "error": f"Google access was revoked or expired ({e}). Reconnect Google."})
        return
    headers = {"Authorization": f"Bearer {token}"}
    stats, errors = {}, []
    if "calendar" in conn.get("services", []):
        try:
            stats["events"] = _sync_calendar(uid, user, headers)
        except Exception as e:
            log.exception("calendar sync failed for %s", uid)
            errors.append(f"Calendar: {str(e)[:120]}")
    if "gmail" in conn.get("services", []):
        try:
            stats["emails"], stats["email_promises"] = _sync_gmail(uid, user, headers)
        except Exception as e:
            log.exception("gmail sync failed for %s", uid)
            errors.append(f"Gmail: {str(e)[:120]}")
    if "drive" in conn.get("services", []):
        try:
            stats["files"] = _sync_drive(uid, user, headers)
        except Exception as e:
            log.exception("drive sync failed for %s", uid)
            errors.append(f"Drive: {str(e)[:120]}")
    ref.update({"last_sync": datetime.now(TZ), "stats": stats, "error": "; ".join(errors) or None, "status": "active"})


def _org_users_by_email(org_id: str) -> dict[str, str]:
    from .workspaces import org_people

    return {(d.get("email") or "").lower(): uid for uid, d in org_people(org_id).items()}


def _sync_calendar(uid: str, user: dict, headers: dict) -> int:
    t = datetime.now(timezone.utc)
    r = requests.get("https://www.googleapis.com/calendar/v3/calendars/primary/events", headers=headers, timeout=30, params={
        "timeMin": (t - timedelta(days=2)).isoformat(), "timeMax": (t + timedelta(days=14)).isoformat(), "singleEvents": "true",
        "orderBy": "startTime", "maxResults": 150,
    })
    r.raise_for_status()
    people = _org_users_by_email(user["org_id"])
    seen, busy = set(), []
    for ev in r.json().get("items", []):
        if ev.get("status") == "cancelled" or "dateTime" not in (ev.get("start") or {}):
            continue  # skip all-day events
        me = next((a for a in ev.get("attendees", []) if a.get("self")), None)
        if me and me.get("responseStatus") == "declined":
            continue
        start, end = ai.parse_iso(ev["start"]["dateTime"]), ai.parse_iso(ev["end"]["dateTime"])
        private = ev.get("visibility") in ("private", "confidential")
        emails = [a.get("email", "").lower() for a in ev.get("attendees", []) if not a.get("resource")]
        doc_id = f"{uid}_{ev['id']}"[:400]
        seen.add(doc_id)
        meet = ev.get("hangoutLink") or next((e.get("uri") for e in (ev.get("conferenceData") or {}).get("entryPoints", []) if e.get("entryPointType") == "video"), None)
        db.collection("events").document(doc_id).set({
            "uid": uid, "org_id": user["org_id"], "provider": "google", "title": "Busy (private)" if private else (ev.get("summary") or "(no title)"),
            "start": start, "end": end, "location": "" if private else (ev.get("location") or "")[:200], "meet_url": meet,
            "html_link": ev.get("htmlLink"), "organizer": (ev.get("organizer") or {}).get("email", ""),
            "attendee_emails": [] if private else emails[:50], "attendee_uids": [] if private else [people[e] for e in emails if e in people],
            "private": private, "updated_at": datetime.now(TZ),
        })
        # Only real meetings count as busy: skip "free" events and long blocks (multi-day, holidays, all-day-ish reminders)
        if ev.get("transparency") != "transparent" and end and end > t and start < t + timedelta(hours=24) and end - start <= timedelta(hours=12):
            busy.append({"start": start, "end": end})
    for s in db.collection("events").where(filter=FieldFilter("uid", "==", uid)).stream():
        if s.id not in seen:
            s.reference.delete()
    # Free/busy only (no titles) on the profile, so colleagues see "In a meeting"
    db.collection("users").document(uid).update({"calendar_busy": busy[:20]})
    return len(seen)


def _body_text(payload: dict) -> str:
    """Prefers text/plain parts; falls back to stripped HTML."""
    plain, rich = [], []

    def walk(p):
        mt, data = p.get("mimeType", ""), (p.get("body") or {}).get("data")
        if data:
            txt = base64.urlsafe_b64decode(data + "===").decode("utf-8", errors="ignore")
            (plain if mt == "text/plain" else rich if mt == "text/html" else []).append(txt)
        for c in p.get("parts", []) or []:
            walk(c)

    walk(payload)
    if plain:
        text = "\n".join(plain)
    else:
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", "\n".join(rich), flags=re.S | re.I)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    # drop quoted replies so old threads aren't re-detected
    text = re.split(r"\n(?:On .{5,80} wrote:|-{2,} ?Original Message ?-{2,}|From: .+\nSent: )", text)[0]
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", text)).strip()


def _sync_gmail(uid: str, user: dict, headers: dict) -> tuple[int, int]:
    from .ingest import _chunk_doc, classify_signals

    q = "newer_than:14d -category:promotions -category:social -category:forums -in:spam -in:trash"
    r = requests.get("https://gmail.googleapis.com/gmail/v1/users/me/messages", headers=headers, timeout=30, params={"q": q, "maxResults": 100})
    r.raise_for_status()
    ids = [m["id"] for m in r.json().get("messages", [])]
    known = {s.id for s in db.collection("external_items").where(filter=FieldFilter("uid", "==", uid)).stream()}
    new = [i for i in ids if f"{uid}_gmail_{i}" not in known][:MAX_EMAILS_PER_SYNC]
    promises = 0
    for mid in new:
        m = requests.get(f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{mid}", headers=headers, timeout=30, params={"format": "full"}).json()
        h = {x["name"].lower(): x["value"] for x in (m.get("payload") or {}).get("headers", [])}
        sender = h.get("from", "")
        sender_name = re.sub(r"\s*<.*>", "", sender).strip('" ') or sender
        subject = h.get("subject", "(no subject)")[:200]
        sent_at = datetime.fromtimestamp(int(m.get("internalDate", "0")) / 1000, TZ)
        text = _body_text(m.get("payload") or {})[:6000]
        item_id = f"{uid}_gmail_{mid}"
        item = {"uid": uid, "org_id": user["org_id"], "provider": "gmail", "kind": "email", "subject": subject, "from": sender[:200],
                "from_name": sender_name[:120], "to": h.get("to", "")[:300], "ts": sent_at, "snippet": html.unescape(m.get("snippet", ""))[:300],
                "url": f"https://mail.google.com/mail/u/0/#all/{m.get('threadId', mid)}", "promise": None, "task_id": None, "dismissed": False}
        sig = classify_signals(f"Subject: {subject}\n{text[:3000]}", sender_name, sent_at, {"members": [uid]}) if text else None
        if sig and sig.is_commitment and sig.confidence >= 0.7 and sig.action:
            item["promise"] = {"committer": sig.committer, "action": sig.action, "due_at": ai.parse_iso(sig.due_at), "confidence": round(sig.confidence, 2)}
            promises += 1
        db.collection("external_items").document(item_id).set(item)
        if text:
            body = f"Email from {sender_name} — {subject}\n{text[:1500]}"
            _chunk_doc(f"mail_{mid}_{uid}"[:400], text=body, embed_text=body, members=[uid],
                       chat={"id": f"mail_{uid}", "name": "Email", "org_id": user["org_id"]}, recheck=False,
                       extra={"source_type": "email", "sender_name": sender_name, "ts": sent_at, "ref": f"mail:{item_id}", "file_name": subject})
    return len(new), promises


def _sync_drive(uid: str, user: dict, headers: dict) -> int:
    """Recent files you own or that were shared with you (last 60 days). Google Docs/Slides/Sheets and text files are read
    as text so Saathi can answer questions about them; everything else is listed with its link. Only you can see or search them."""
    from .ingest import _chunk_doc

    since = (datetime.now(timezone.utc) - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%S")
    r = requests.get("https://www.googleapis.com/drive/v3/files", headers=headers, timeout=30, params={
        "q": f"modifiedTime > '{since}' and trashed = false and mimeType != 'application/vnd.google-apps.folder'",
        "orderBy": "modifiedTime desc", "pageSize": MAX_DRIVE_FILES, "corpora": "user",
        "fields": "files(id,name,mimeType,modifiedTime,webViewLink,iconLink,size,owners(displayName,emailAddress),lastModifyingUser(displayName),shared)",
    })
    r.raise_for_status()
    seen = set()
    for f in r.json().get("files", []):
        item_id = f"{uid}_drive_{f['id']}"[:400]
        seen.add(item_id)
        modified = ai.parse_iso(f.get("modifiedTime"))
        ref = db.collection("external_items").document(item_id)
        old = ref.get().to_dict() or {}
        owner = (f.get("owners") or [{}])[0]
        item = {"uid": uid, "org_id": user["org_id"], "provider": "drive", "kind": "file", "name": f.get("name", "")[:200], "mime": f.get("mimeType", ""),
                "ts": modified, "url": f.get("webViewLink"), "icon": f.get("iconLink"), "owner": owner.get("displayName") or owner.get("emailAddress", ""),
                "modified_by": (f.get("lastModifyingUser") or {}).get("displayName", ""), "shared": bool(f.get("shared")), "size": int(f.get("size") or 0),
                "indexed": old.get("indexed", False)}
        changed = not old or old.get("ts") != modified
        text = ""
        if changed and (f["mimeType"] in DRIVE_TEXT_EXPORT or f["mimeType"] in DRIVE_TEXT_DOWNLOAD):
            if f["mimeType"] in DRIVE_TEXT_EXPORT:
                x = requests.get(f"https://www.googleapis.com/drive/v3/files/{f['id']}/export", headers=headers, timeout=30,
                                 params={"mimeType": DRIVE_TEXT_EXPORT[f["mimeType"]]})
            elif int(f.get("size") or 0) <= 2_000_000:
                x = requests.get(f"https://www.googleapis.com/drive/v3/files/{f['id']}", headers=headers, timeout=30, params={"alt": "media"})
            else:
                x = None
            if x is not None and x.ok:
                text = x.content[:200_000].decode("utf-8", errors="ignore").strip()
        if changed and text:
            for c in db.collection("chunks").where(filter=FieldFilter("ref", "==", f"drive:{item_id}")).stream():
                c.reference.delete()
            chat = {"id": f"drive_{uid}", "name": "Google Drive", "org_id": user["org_id"]}
            extra = {"source_type": "drive", "file_name": item["name"], "sender_name": item["modified_by"] or item["owner"], "ts": modified, "ref": f"drive:{item_id}"}
            head = f"Drive file: {item['name']} (owner {item['owner']})\n{text[:1400]}"
            _chunk_doc(f"drv_{f['id']}_{uid}_0"[:400], text=head, embed_text=head, members=[uid], chat=chat, recheck=False, extra=extra)
            for i, start in enumerate(range(1400, min(len(text), 6000), 1500), start=1):
                piece = text[start:start + 1500]
                _chunk_doc(f"drv_{f['id']}_{uid}_{i}"[:400], text=piece, embed_text=f"{item['name']}\n{piece}", members=[uid], chat=chat, recheck=False, extra=extra)
            item["indexed"] = True
            item["snippet"] = re.sub(r"\s+", " ", text[:280])
        elif old.get("snippet"):
            item["snippet"] = old["snippet"]
        ref.set(item)
    # files that fell out of the window: forget them and their index
    for s in db.collection("external_items").where(filter=FieldFilter("uid", "==", uid)).where(filter=FieldFilter("provider", "==", "drive")).stream():
        if s.id not in seen:
            for c in db.collection("chunks").where(filter=FieldFilter("ref", "==", f"drive:{s.id}")).stream():
                c.reference.delete()
            s.reference.delete()
    return len(seen)


# ---------------- email promises -> tasks ----------------

def _item_for(item_id: str, user: dict):
    ref = db.collection("external_items").document(item_id)
    snap = ref.get()
    if not snap.exists or snap.get("uid") != user["uid"]:
        raise HTTPException(404, "Item not found")
    return ref, snap.to_dict()


@router.post("/items/{item_id}/track")
def track_email_promise(item_id: str, user=Depends(current_user)):
    from .main import new_task

    ref, it = _item_for(item_id, user)
    if it.get("task_id"):
        return {"task_id": it["task_id"]}
    p = it.get("promise") or {}
    mine = (p.get("committer") or "").split()[:1] == user["name"].split()[:1]
    title = p.get("action") if mine else f"Follow up: {p.get('committer') or it.get('from_name')} — {p.get('action') or it.get('subject')}"
    task_id = new_task(user, title or it["subject"], due_at=p.get("due_at"), kind="promise", source_ref=f"mail:{item_id}", counterparty=p.get("committer"))
    ref.update({"task_id": task_id})
    return {"task_id": task_id}


@router.post("/items/{item_id}/dismiss")
def dismiss_email_promise(item_id: str, user=Depends(current_user)):
    ref, _ = _item_for(item_id, user)
    ref.update({"dismissed": True})
    return {"ok": True}
