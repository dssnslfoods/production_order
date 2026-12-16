"""Firebase ID-token verification with role-based access control.

Roles: super_admin, admin, approver, reviewer, staff
- super_admin: full access across all factories, manages factories
- admin: full access within their factory (user management, settings, all operations)
- approver: final approval/return-to-review of reviewed records, view orders, export
- reviewer: confirms staff-submitted scans are correct and sends them to the approver
- staff: scan files, upload to queue, view orders (no approve, no settings)

The first user to log in when no users exist is auto-promoted to super_admin.
"""
import os
import threading
import time

from fastapi import Header, HTTPException
from firebase_admin import auth as fb_auth

import firestore_store as store


def _allowed():
    raw = os.environ.get("ALLOWED_EMAILS", "").strip()
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


# Every API call passes through here, so the user's role/factory is kept for a
# short while instead of being read from Firestore on each request.  A role or
# factory change made on this process clears it at once (forget_user); other
# processes pick it up within USER_CACHE_TTL seconds.
USER_CACHE_TTL = 30
_user_cache = {}
_user_cache_lock = threading.Lock()


def forget_user(uid=None):
    """Drop the cached role/factory of one user (or everyone)."""
    with _user_cache_lock:
        if uid is None:
            _user_cache.clear()
        else:
            _user_cache.pop(uid, None)


def _user_info(uid, email):
    now = time.monotonic()
    with _user_cache_lock:
        hit = _user_cache.get(uid)
        if hit and now - hit[0] < USER_CACHE_TTL:
            return hit[1]
    # If user was explicitly created by admin (exists in Firestore), skip ALLOWED_EMAILS
    existing = store.get_user_doc(uid)
    if not existing:
        allow = _allowed()
        if allow and email not in allow:
            raise HTTPException(status_code=403, detail="อีเมลนี้ไม่มีสิทธิ์ใช้งาน")
        info = store.get_user_info(uid, email)  # creates the user doc
    else:
        info = {
            "role": store.normalize_role(existing.get("role", "staff")),
            "factory_id": existing.get("factory_id"),
            "factory_code": existing.get("factory_code"),
            "factory_name": existing.get("factory_name"),
        }
    with _user_cache_lock:
        _user_cache[uid] = (now, info)
    return info


# A plain def, not async: FastAPI runs it in its threadpool, so the Firestore
# read below no longer holds up every other request on the event loop.
def verify_token(authorization: str = Header(default="")):
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="ต้องเข้าสู่ระบบก่อน (missing token)")
    token = authorization.split(" ", 1)[1].strip()
    store._init()
    try:
        decoded = fb_auth.verify_id_token(token)
    except Exception:
        raise HTTPException(status_code=401, detail="โทเคนไม่ถูกต้องหรือหมดอายุ")
    uid = decoded.get("uid")
    email = (decoded.get("email") or "").lower()
    info = _user_info(uid, email)
    return {
        "uid": uid,
        "email": decoded.get("email"),
        "role": info["role"],
        "factory_id": info.get("factory_id"),
        "factory_code": info.get("factory_code"),
        "factory_name": info.get("factory_name"),
    }


def require_role(*roles):
    """Factory that returns a FastAPI dependency checking the user has one of the given roles."""
    def _check(authorization: str = Header(default="")):
        user = verify_token(authorization)
        if user["role"] not in roles:
            raise HTTPException(status_code=403, detail=f"ต้องมีสิทธิ์ {'/'.join(roles)} เท่านั้น (คุณเป็น {user['role']})")
        return user
    return _check
