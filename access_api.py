"""
Plans & Limits for Ox-Bridge (and later the Kids app).

Everything here is controlled from the admin dashboard, with no code changes:
  * a master switch (payments OFF = everything stays free, exactly like today)
  * plans and prices
  * per-feature allowances that reset on a rolling window (like Claude: the window starts at your first use)
  * paywall wording, test accounts, grant / revoke premium, reset a student's wait
Payments are made safe: the SERVER decides the price, checks the amount Paystack really received,
and accepts each payment reference only once.

Loaded from main.py with:
    try:
        import access_api
        access_api.setup(globals())
    except Exception as _e:
        print(f"[ACCESS] not loaded: {_e}")
"""
import os, re, json, time, math, threading
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse

# ---- defaults (only used the first time; after that the admin dashboard owns these) ----
DEFAULT_FEATURES = [   # key, label, free uses, premium uses (-1 = unlimited), window hours
    ("past_questions", "Past questions practice", 1, 5, 5),
    ("learn_ai",       "AI topic lessons",        1, 5, 5),
    ("theory_lesson",  "Theory lessons",          1, 5, 5),
    ("waec_theory",    "WAEC / NECO theory",      1, 5, 5),
    ("smart_study",    "Smart Study lessons",     1, 5, 5),
    ("quiz",           "Quiz Arena",              1, 5, 5),
    ("mock_test",      "Mock tests",              1, 5, 5),
    ("post_utme",      "Post-UTME practice",      1, 5, 5),
    ("study_video",    "Study videos",            1, 5, 5),
    ("ai_chat",        "AI Tutor messages",       4, 10, 5),
    ("ai_image",       "AI Tutor image uploads",  1, 5, 5),
]
DEFAULT_PLANS = [      # code, name, price in naira, days, note   (placeholder prices: set yours in the admin dashboard)
    ("weekly",   "Weekly",   500,  7,  "Try Premium for a week"),
    ("biweekly", "2 Weeks",  900,  14, ""),
    ("monthly",  "Monthly",  1500, 30, "Best value"),
]
DEFAULT_SETTINGS = {
    "payments_enabled": "0",
    "test_usernames": "",
    "msg_free": "You have used your free {label} for now. It resets in {time}. Upgrade to Premium to keep going.",
    "msg_premium": "You have reached your Premium limit for {label}. It resets in {time}.",
    "msg_locked": "{label} is a Premium feature. Upgrade to unlock it.",
    "callback_origins": "https://ox-bridgelearninghub.com.ng,https://www.ox-bridgelearninghub.com.ng",
}


class PaywallBlocked(Exception):
    def __init__(self, payload):
        super().__init__(payload.get("message", "Limit reached"))
        self.payload = payload


# ----------------------------------------------------------------- pure helpers
def fmt_wait(seconds):
    s = max(0, int(math.ceil(seconds)))
    h, rem = divmod(s, 3600)
    m = rem // 60
    if h:
        return f"{h}h {m}m" if m else f"{h}h"
    if m:
        return f"{m}m"
    return f"{max(s, 1)}s"


def parse_iso(s):
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def step(now, start, uses, limit, window_h, n=1):
    """
    One rolling-window decision. The window opens at the first use and closes `window_h` hours later;
    when it closes the count starts again from zero. limit < 0 means unlimited, limit == 0 means not available.
    """
    W = timedelta(hours=max(1, window_h))
    if limit < 0:
        return {"allowed": True, "unlimited": True, "used": 0, "limit": -1, "remaining": -1, "resets_at": None}
    active = start is not None and now < start + W
    used = uses if active else 0
    begin = start if active else now
    if used + n > limit:
        return {"allowed": False, "used": used, "limit": limit, "remaining": max(0, limit - used),
                "resets_at": (begin + W) if (active and limit > 0) else None, "start": start, "uses": uses}
    return {"allowed": True, "used": used + n, "limit": limit, "remaining": limit - used - n,
            "resets_at": begin + W, "start": begin, "uses": used + n}


def fill(template, **kw):
    out = str(template or "")
    for k, v in kw.items():
        out = out.replace("{" + k + "}", str(v))
    return out


def new_expiry(current_expiry, days, today=None):
    """Buying again while still premium adds on top of the remaining time instead of wasting it."""
    today = today or datetime.now(timezone.utc).date()
    base = today
    try:
        cur = datetime.strptime(current_expiry, "%Y-%m-%d").date() if current_expiry else None
        if cur and cur > today:
            base = cur
    except Exception:
        pass
    return (base + timedelta(days=int(days))).strftime("%Y-%m-%d")


def safe_callback(url, allowed_csv):
    allowed = [o.strip().rstrip("/") for o in (allowed_csv or "").split(",") if o.strip()]
    try:
        u = urlparse(url or "")
        origin = f"{u.scheme}://{u.netloc}".rstrip("/")
        if origin in allowed:
            return (url or "").split("#")[0]
    except Exception:
        pass
    return (allowed[0] + "/") if allowed else "https://ox-bridgelearninghub.com.ng/"


def clean_int(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except Exception:
        return default


# ----------------------------------------------------------------- web part
def setup(g):
    from fastapi import Request, HTTPException, Depends
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel
    from sqlalchemy import Column, Integer, String, Text, Boolean, UniqueConstraint
    from typing import Optional, List

    app, Base, engine, get_db, User = g["app"], g["Base"], g["engine"], g["get_db"], g["User"]
    decode_token, verify_admin, now_str = g["decode_token"], g["verify_admin"], g["now_str"]
    is_premium_active, apply_premium_update = g["is_premium_active"], g["apply_premium_update"]
    PAYSTACK_SECRET_KEY, add_paystack_fee = g.get("PAYSTACK_SECRET_KEY"), g["add_paystack_fee"]
    PAYSTACK_BASE_URL = g.get("PAYSTACK_BASE_URL", "https://api.paystack.co")
    http = g.get("httpx")

    class AccSetting(Base):
        __tablename__ = "acc_settings"
        id    = Column(Integer, primary_key=True, index=True)
        key   = Column(String, unique=True, index=True)
        value = Column(Text)

    class AccPlan(Base):
        __tablename__ = "acc_plans"
        id     = Column(Integer, primary_key=True, index=True)
        code   = Column(String, unique=True, index=True)
        name   = Column(String)
        price  = Column(Integer, default=0)          # naira, before the Paystack fee gross-up
        days   = Column(Integer, default=30)
        active = Column(Boolean, default=True)
        sort   = Column(Integer, default=0)
        note   = Column(String, nullable=True)

    class AccFeature(Base):
        __tablename__ = "acc_features"
        id           = Column(Integer, primary_key=True, index=True)
        key          = Column(String, unique=True, index=True)
        label        = Column(String)
        enabled      = Column(Boolean, default=True)
        free_uses    = Column(Integer, default=1)
        premium_uses = Column(Integer, default=5)     # -1 = unlimited
        window_hours = Column(Integer, default=5)
        sort         = Column(Integer, default=0)

    class AccUsage(Base):
        __tablename__ = "acc_usage"
        __table_args__ = (UniqueConstraint("owner", "feature", name="uq_acc_usage_owner_feature"),)
        id           = Column(Integer, primary_key=True, index=True)
        owner        = Column(String, index=True)     # "u:<user id>" for the hub, "k:<child id>" for the kids app
        feature      = Column(String, index=True)
        window_start = Column(String)
        uses         = Column(Integer, default=0)

    class AccPayment(Base):
        __tablename__ = "acc_payments"
        id            = Column(Integer, primary_key=True, index=True)
        reference     = Column(String, unique=True, index=True)
        username      = Column(String, index=True)
        plan_code     = Column(String)
        days          = Column(Integer, default=30)
        base_naira    = Column(Integer, default=0)
        expected_kobo = Column(Integer, default=0)
        amount_kobo   = Column(Integer, nullable=True)
        status        = Column(String, default="pending")    # pending | paid | mismatch
        created_at    = Column(String, index=True)
        paid_at       = Column(String, nullable=True)

    try:
        Base.metadata.create_all(bind=engine, checkfirst=True)
        print("[DB] access (plans & limits) tables created/verified [OK]")
    except Exception as e:
        print(f"[DB ERROR - access create_all] {e}")

    # ---- first-run seed (never overwrites what the admin has set) ----
    def seed():
        db = next(get_db())
        try:
            have = {s.key for s in db.query(AccSetting).all()}
            for k, v in DEFAULT_SETTINGS.items():
                if k not in have:
                    db.add(AccSetting(key=k, value=v))
            if not db.query(AccFeature).count():
                for i, (k, label, fr, pr, w) in enumerate(DEFAULT_FEATURES):
                    db.add(AccFeature(key=k, label=label, enabled=True, free_uses=fr, premium_uses=pr, window_hours=w, sort=i))
            if not db.query(AccPlan).count():
                for i, (c, n, p, d, note) in enumerate(DEFAULT_PLANS):
                    db.add(AccPlan(code=c, name=n, price=p, days=d, active=True, sort=i, note=note))
            db.commit()
        except Exception as e:
            db.rollback()
            print(f"[ACCESS] seed skipped: {e}")
        finally:
            try: db.close()
            except Exception: pass
    seed()

    # ---- small cache so a limit check does not hit the database three times ----
    cache = {"t": 0.0, "settings": {}, "features": {}}
    lock = threading.Lock()

    def load(db, force=False):
        with lock:
            if not force and time.time() - cache["t"] < 20 and cache["features"]:
                return cache
            st = dict(DEFAULT_SETTINGS)
            for r in db.query(AccSetting).all():
                st[r.key] = r.value
            feats = {f.key: {"key": f.key, "label": f.label, "enabled": bool(f.enabled), "free": int(f.free_uses if f.free_uses is not None else 1),
                             "premium": int(f.premium_uses if f.premium_uses is not None else 5), "window": int(f.window_hours or 5)}
                     for f in db.query(AccFeature).all()}
            cache.update(t=time.time(), settings=st, features=feats)
            return cache

    def drop_cache():
        cache["t"] = 0.0

    def enforced(st, username):
        if st.get("payments_enabled") == "1":
            return True
        tests = {u.strip().lower() for u in (st.get("test_usernames") or "").replace("\n", ",").split(",") if u.strip()}
        return bool(username) and username.lower() in tests

    # ---- who is calling ----
    def bearer(request):
        a = request.headers.get("authorization") or ""
        return a[7:].strip() if a.lower().startswith("bearer ") else ""

    def current_user(request, db):
        uname = decode_token(bearer(request)) if bearer(request) else None
        user = db.query(User).filter(User.username == uname).first() if uname else None
        if not user:
            raise HTTPException(401, "Please log in again")
        return user

    def premium_of(user):
        return bool(is_premium_active(user.is_premium, user.premium_expires))

    # ---- the limit engine ----
    def blocked_payload(f, premium, res, st):
        locked = res["limit"] == 0
        wait = None
        if res.get("resets_at") is not None:
            wait = max(0, int((res["resets_at"] - datetime.now(timezone.utc)).total_seconds()))
        tpl = st["msg_locked"] if (locked and not premium) else (st["msg_premium"] if premium else st["msg_free"])
        msg = fill(tpl, label=f["label"], time=fmt_wait(wait) if wait is not None else "a while", limit=res["limit"])
        return {"feature": f["key"], "label": f["label"], "premium": premium, "limit": res["limit"], "used": res["used"],
                "locked": locked, "wait_seconds": wait, "resets_at": res["resets_at"].isoformat() if res.get("resets_at") else None,
                "can_upgrade": not premium, "message": msg}

    def consume(db, owner, premium, wants):
        """Check every wanted feature first, then count them all together (so a blocked image upload never wastes a chat message)."""
        c = load(db)
        now = datetime.now(timezone.utc)
        todo = []
        for key, n in wants:
            f = c["features"].get(key)
            if not f or not f["enabled"]:
                continue
            limit = f["premium"] if premium else f["free"]
            row = db.query(AccUsage).filter(AccUsage.owner == owner, AccUsage.feature == key).with_for_update().first()
            res = step(now, parse_iso(row.window_start) if row else None, row.uses if row else 0, limit, f["window"], n)
            if not res["allowed"]:
                raise PaywallBlocked(blocked_payload(f, premium, res, c["settings"]))
            todo.append((f, row, res, key))
        for f, row, res, key in todo:
            if res.get("unlimited"):
                continue
            if row is None:
                db.add(AccUsage(owner=owner, feature=key, window_start=res["start"].isoformat(), uses=res["uses"]))
            else:
                row.window_start, row.uses = res["start"].isoformat(), res["uses"]
        db.commit()
        first = todo[0][2] if todo else None
        return {"allowed": True, "enforced": True, "feature": todo[0][3] if todo else None,
                "used": first["used"] if first else 0, "limit": first["limit"] if first else -1,
                "remaining": first["remaining"] if first else -1,
                "resets_at": first["resets_at"].isoformat() if first and first.get("resets_at") else None}

    def gate(db, username, features, request=None):
        """Called from main.py for the AI Tutor (server-enforced, because AI costs money)."""
        c = load(db)
        if not enforced(c["settings"], username):
            return
        user = db.query(User).filter(User.username == username).first()
        if not user:
            raise HTTPException(404, "User not found")
        if request is not None:
            tok_user = decode_token(bearer(request)) if bearer(request) else None
            if (tok_user or "").lower() != (username or "").lower():
                raise HTTPException(401, "Please log in again")
        consume(db, f"u:{user.id}", premium_of(user), [(k, 1) for k in features])

    g["_access_gate_impl"] = gate
    g["_access_consume"] = consume          # for the Kids app later: owner "k:<child id>", premium taken from the parent
    g["_access_enforced"] = lambda db, username: enforced(load(db)["settings"], username)

    @app.exception_handler(PaywallBlocked)
    async def _paywall_handler(request, exc):
        return JSONResponse(status_code=402, content={"detail": exc.payload["message"], "paywall": exc.payload})

    # ---- schemas ----
    class UseIn(BaseModel):
        feature: str

    class PayStartIn(BaseModel):
        plan: str
        callback_url: str = ""

    class PayVerifyIn(BaseModel):
        reference: str

    # ================= student routes =================
    def plan_cards(db, c):
        out = []
        for p in db.query(AccPlan).filter(AccPlan.active == True).all():   # noqa: E712
            out.append({"code": p.code, "name": p.name, "price": int(p.price or 0), "days": int(p.days or 0),
                        "pay_total": int(add_paystack_fee(int(p.price or 0))) if (p.price or 0) > 0 else 0, "note": p.note or "", "sort": p.sort or 0})
        return sorted(out, key=lambda x: x["sort"])

    @app.get("/access/config")
    def access_config(db=Depends(get_db)):
        c = load(db)
        feats = sorted(c["features"].values(), key=lambda f: f["key"])
        return {"payments_enabled": c["settings"].get("payments_enabled") == "1", "plans": plan_cards(db, c),
                "features": [{"key": f["key"], "label": f["label"], "free": f["free"], "premium": f["premium"], "window_hours": f["window"]}
                             for f in feats if f["enabled"]]}

    @app.get("/access/status")
    def access_status(request: Request, db=Depends(get_db)):
        user = current_user(request, db)
        c = load(db)
        prem = premium_of(user)
        now = datetime.now(timezone.utc)
        rows = {r.feature: r for r in db.query(AccUsage).filter(AccUsage.owner == f"u:{user.id}").all()}
        feats = []
        for f in c["features"].values():
            if not f["enabled"]:
                continue
            limit = f["premium"] if prem else f["free"]
            r = rows.get(f["key"])
            start = parse_iso(r.window_start) if r else None
            active = start is not None and now < start + timedelta(hours=f["window"])
            used = r.uses if (r and active) else 0
            feats.append({"key": f["key"], "label": f["label"], "limit": limit, "used": used,
                          "remaining": -1 if limit < 0 else max(0, limit - used),
                          "resets_at": (start + timedelta(hours=f["window"])).isoformat() if active else None})
        on = enforced(c["settings"], user.username)
        return {"enabled_for_you": on, "payments_open": c["settings"].get("payments_enabled") == "1", "premium": prem,
                "premium_expires": user.premium_expires if prem else None, "plan": getattr(user, "premium_plan", None) if prem else None,
                "features": sorted(feats, key=lambda x: x["key"]), "plans": plan_cards(db, c)}

    @app.post("/access/use")
    def access_use(data: UseIn, request: Request, db=Depends(get_db)):
        """The app calls this right before starting a limited feature. Allowed -> one use is counted; blocked -> 402 with the paywall details."""
        user = current_user(request, db)
        c = load(db)
        if not enforced(c["settings"], user.username):
            return {"allowed": True, "enforced": False}
        key = re.sub(r"[^a-z0-9_]", "", (data.feature or "").lower())[:40]
        return consume(db, f"u:{user.id}", premium_of(user), [(key, 1)])

    # ================= payments (server decides the price) =================
    def paystack_get(path):
        headers = {"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}"}
        if http is not None:
            return http.get(f"{PAYSTACK_BASE_URL}{path}", headers=headers, timeout=15).json()
        import requests
        return requests.get(f"{PAYSTACK_BASE_URL}{path}", headers=headers, timeout=15).json()

    def paystack_post(path, body):
        headers = {"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"}
        if http is not None:
            return http.post(f"{PAYSTACK_BASE_URL}{path}", headers=headers, json=body, timeout=15).json()
        import requests
        return requests.post(f"{PAYSTACK_BASE_URL}{path}", headers=headers, json=body, timeout=15).json()

    @app.post("/pay/start")
    def pay_start(data: PayStartIn, request: Request, db=Depends(get_db)):
        if not PAYSTACK_SECRET_KEY:
            raise HTTPException(500, "Payment provider is not configured")
        user = current_user(request, db)
        c = load(db)
        if not enforced(c["settings"], user.username):
            raise HTTPException(403, "Premium is not open yet. Please check back soon.")
        plan = db.query(AccPlan).filter(AccPlan.code == (data.plan or "").strip().lower(), AccPlan.active == True).first()   # noqa: E712
        if not plan or (plan.price or 0) <= 0:
            raise HTTPException(400, "That plan is not available")
        charge_kobo = int(add_paystack_fee(int(plan.price))) * 100
        email = (user.email or "").strip() or f"{user.username}@oxbridgelearninghub.ng.com"
        callback = safe_callback(data.callback_url, c["settings"].get("callback_origins"))
        try:
            res = paystack_post("/transaction/initialize", {
                "email": email, "amount": charge_kobo, "callback_url": callback,
                "metadata": {"username": user.username, "plan": plan.code, "app_type": "oxbridge", "purpose": "oxbridge_access"}})
        except Exception as e:
            raise HTTPException(502, "Could not reach the payment provider. Try again.")
        if not res.get("status"):
            raise HTTPException(400, res.get("message", "Could not start the payment"))
        ref = res["data"]["reference"]
        db.add(AccPayment(reference=ref, username=user.username, plan_code=plan.code, days=int(plan.days or 30), base_naira=int(plan.price),
                          expected_kobo=charge_kobo, status="pending", created_at=now_str()))
        db.commit()
        return {"authorization_url": res["data"]["authorization_url"], "reference": ref}

    def settle(db, reference, require_user=None, tx=None):
        pay = db.query(AccPayment).filter(AccPayment.reference == reference).with_for_update().first()
        if not pay:
            raise HTTPException(404, "Unknown payment")
        if require_user and pay.username != require_user:
            raise HTTPException(403, "This payment belongs to another account")
        if pay.status == "paid":
            return {"success": True, "already_applied": True}
        if tx is None:
            try:
                tx = (paystack_get(f"/transaction/verify/{reference}") or {}).get("data") or {}
            except Exception:
                raise HTTPException(502, "Could not reach the payment provider")
        if tx.get("status") != "success":
            raise HTTPException(400, "Payment not successful yet")
        paid = int(tx.get("amount") or 0)
        if paid < int(pay.expected_kobo or 0) or (tx.get("currency") or "NGN") != "NGN":
            pay.status = "mismatch"
            pay.amount_kobo = paid
            db.commit()
            raise HTTPException(400, "The amount paid does not match the plan price. Please contact support with your payment reference.")
        user = db.query(User).filter(User.username == pay.username).first()
        if not user:
            raise HTTPException(404, "Account not found")
        cur = user.premium_expires if premium_of(user) else None
        expiry = new_expiry(cur, pay.days)
        apply_premium_update(db, "oxbridge", pay.username, pay.plan_code, expiry)
        pay.status, pay.amount_kobo, pay.paid_at = "paid", paid, now_str()
        try:
            db.add(g["Notification"](user_id=user.id, message=f"Premium is active until {expiry}. Thank you!", created_at=now_str()))
        except Exception:
            pass
        db.commit()
        return {"success": True, "premium_expires": expiry, "premium_plan": pay.plan_code}

    g["_access_settle_webhook"] = settle

    @app.post("/pay/verify")
    def pay_verify(data: PayVerifyIn, request: Request, db=Depends(get_db)):
        if not PAYSTACK_SECRET_KEY:
            raise HTTPException(500, "Payment provider is not configured")
        user = current_user(request, db)
        return settle(db, (data.reference or "").strip(), require_user=user.username)

    # ================= admin =================
    class AdminSave(BaseModel):
        payments_enabled: Optional[bool] = None
        test_usernames: Optional[str] = None
        msg_free: Optional[str] = None
        msg_premium: Optional[str] = None
        msg_locked: Optional[str] = None
        callback_origins: Optional[str] = None
        plans: Optional[List[dict]] = None
        features: Optional[List[dict]] = None

    class AdminUser(BaseModel):
        username: str
        action: str            # lookup | grant_days | revoke | reset_limits
        days: int = 0

    def set_setting(db, key, value):
        row = db.query(AccSetting).filter(AccSetting.key == key).first()
        if row:
            row.value = value
        else:
            db.add(AccSetting(key=key, value=value))

    @app.get("/admin/access/overview")
    def admin_access_overview(db=Depends(get_db), admin_ok: bool = Depends(verify_admin)):
        c = load(db, force=True)
        plans = [{"code": p.code, "name": p.name, "price": p.price, "days": p.days, "active": bool(p.active), "note": p.note or "", "sort": p.sort or 0}
                 for p in db.query(AccPlan).all()]
        feats = [{"key": f.key, "label": f.label, "enabled": bool(f.enabled), "free_uses": f.free_uses, "premium_uses": f.premium_uses,
                  "window_hours": f.window_hours, "sort": f.sort or 0} for f in db.query(AccFeature).all()]
        pays = db.query(AccPayment).all()
        paid = [p for p in pays if p.status == "paid"]
        cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        by_day = {}
        for p in paid:
            if (p.paid_at or "") >= cutoff:
                d = (p.paid_at or "")[:10]
                by_day[d] = by_day.get(d, 0) + int(p.base_naira or 0)
        recent = sorted(pays, key=lambda p: p.created_at or "", reverse=True)[:40]
        return {
            "settings": {**{k: c["settings"].get(k, "") for k in DEFAULT_SETTINGS}, "payments_enabled": c["settings"].get("payments_enabled") == "1"},
            "plans": sorted(plans, key=lambda x: x["sort"]), "features": sorted(feats, key=lambda x: x["sort"]),
            "stats": {"premium_users": db.query(User).filter(User.is_premium == True).count(),   # noqa: E712
                      "paid_payments": len(paid), "revenue_total_naira": sum(int(p.base_naira or 0) for p in paid),
                      "revenue_last_30_days_naira": sum(by_day.values()), "revenue_by_day": [{"date": d, "naira": by_day[d]} for d in sorted(by_day)],
                      "pending_or_mismatch": len(pays) - len(paid)},
            "recent_payments": [{"reference": p.reference, "username": p.username, "plan": p.plan_code, "naira": p.base_naira, "status": p.status,
                                 "created_at": p.created_at, "paid_at": p.paid_at} for p in recent]}

    @app.post("/admin/access/save")
    def admin_access_save(data: AdminSave, db=Depends(get_db), admin_ok: bool = Depends(verify_admin)):
        if data.payments_enabled is not None:
            set_setting(db, "payments_enabled", "1" if data.payments_enabled else "0")
        for k in ("test_usernames", "msg_free", "msg_premium", "msg_locked", "callback_origins"):
            v = getattr(data, k)
            if v is not None:
                set_setting(db, k, str(v)[:1000])
        for p in (data.plans or []):
            code = re.sub(r"[^a-z0-9_\-]", "", str(p.get("code", "")).lower())[:20]
            if len(code) < 2:
                raise HTTPException(400, "Each plan needs a short code, like weekly")
            row = db.query(AccPlan).filter(AccPlan.code == code).first() or AccPlan(code=code)
            row.name = str(p.get("name") or code)[:40]
            row.price = clean_int(p.get("price"), 0, 1_000_000, 0)
            row.days = clean_int(p.get("days"), 1, 3650, 30)
            row.active = bool(p.get("active", True))
            row.sort = clean_int(p.get("sort"), 0, 99, 0)
            row.note = str(p.get("note") or "")[:80]
            db.add(row)
        for f in (data.features or []):
            key = re.sub(r"[^a-z0-9_]", "", str(f.get("key", "")).lower())[:40]
            row = db.query(AccFeature).filter(AccFeature.key == key).first()
            if not row:
                raise HTTPException(400, f"Unknown feature: {key}")
            row.enabled = bool(f.get("enabled", True))
            row.free_uses = clean_int(f.get("free_uses"), -1, 1000, row.free_uses)
            row.premium_uses = clean_int(f.get("premium_uses"), -1, 1000, row.premium_uses)
            row.window_hours = clean_int(f.get("window_hours"), 1, 168, row.window_hours or 5)
        db.commit()
        drop_cache()
        return {"ok": True}

    @app.post("/admin/access/user")
    def admin_access_user(data: AdminUser, db=Depends(get_db), admin_ok: bool = Depends(verify_admin)):
        user = db.query(User).filter(User.username == (data.username or "").strip()).first()
        if not user:
            raise HTTPException(404, "Student not found")
        act = (data.action or "").lower()
        if act == "grant_days":
            days = clean_int(data.days, 1, 3650, 0)
            if not days:
                raise HTTPException(400, "Enter the number of days")
            exp = new_expiry(user.premium_expires if premium_of(user) else None, days)
            apply_premium_update(db, "oxbridge", user.username, "admin_grant", exp)
        elif act == "revoke":
            db.execute(g["text"]("UPDATE users SET is_premium = FALSE, premium_expires = NULL WHERE id = :i"), {"i": user.id})
            db.commit()
        elif act == "reset_limits":
            db.query(AccUsage).filter(AccUsage.owner == f"u:{user.id}").delete(synchronize_session=False)
            db.commit()
        elif act != "lookup":
            raise HTTPException(400, "Unknown action")
        db.refresh(user)
        rows = db.query(AccUsage).filter(AccUsage.owner == f"u:{user.id}").all()
        return {"username": user.username, "email": user.email, "premium": premium_of(user), "premium_expires": user.premium_expires,
                "plan": getattr(user, "premium_plan", None),
                "usage": [{"feature": r.feature, "uses": r.uses, "window_start": r.window_start} for r in rows]}

    print("[ACCESS] plans & limits loaded [OK]")
