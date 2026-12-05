"""
BrainBoost / Ox-Bridge Kids - backend for the children's app.

Lives in its OWN file so main.py does not grow. main.py only needs:

    try:
        import kids_api
        kids_api.setup(globals())
    except Exception as _e:
        print(f"[KIDS] not loaded: {_e}")        # a problem here can never stop the main app

Design rules
  * Parents sign in with the normal Ox-Bridge account (same login, same Google sign-in).
  * Children never use email or Google. A child has a nickname + 4-digit PIN under a parent,
    or taps their avatar on a device where the parent is already signed in.
  * A child's token only works on /kids/* routes (it has no "sub", so the main app rejects it).
  * Kids data lives in its own tables (kid_*), never mixed with the hub's feed, battles or leaderboard.
  * Only a nickname and an avatar are stored about a child. No photos, no email, no chat.
"""
import os, re, json, time, secrets, threading
from datetime import datetime, timezone, timedelta

BANDS = ("little", "nursery", "primary")           # ages 1-3, 3-5, 5-11 (same names as the kids app)
MAX_CHILDREN = 6
MAX_DATA_BYTES = 60000
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I/L so parents can read it out loud
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NICK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,15}$")


# ----------------------------------------------------------------- pure helpers (no web framework needed)
def clean_nick(s):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if _NICK_RE.match(s) else None


def clean_avatar(s):
    s = str(s or "").strip()[:8]
    s = "".join(ch for ch in s if ord(ch) > 127)               # emoji only, never markup or letters
    return s or "\U0001F42E"


def valid_pin(p):
    return bool(re.match(r"^\d{4}$", str(p or "")))


def clean_band(b, default="nursery"):
    return b if b in BANDS else default


def new_family_code():
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))


def _int(v, lo=0, hi=10**7):
    try:
        return max(lo, min(hi, int(v)))
    except Exception:
        return lo


def clean_progress(c):
    """Whatever the phone sends is trimmed to the shape we expect (numbers only, capped sizes)."""
    c = c if isinstance(c, dict) else {}
    out = {"stars": _int(c.get("stars")), "streak": {"last": "", "n": 0}, "stats": {}, "diff": {}, "days": {}}
    st = c.get("streak") if isinstance(c.get("streak"), dict) else {}
    last = str(st.get("last") or "")
    out["streak"] = {"last": last if _DAY_RE.match(last) else "", "n": _int(st.get("n"), 0, 3650)}
    stats = c.get("stats") if isinstance(c.get("stats"), dict) else {}
    for k, v in list(stats.items())[:60]:
        if isinstance(v, dict) and re.match(r"^[A-Za-z0-9_\-]{1,30}$", str(k)):
            out["stats"][str(k)] = {x: _int(v.get(x), 0, 10**6) for x in ("r", "w", "s")}
    diff = c.get("diff") if isinstance(c.get("diff"), dict) else {}
    for k, v in list(diff.items())[:60]:
        if isinstance(v, dict) and re.match(r"^[A-Za-z0-9_\-]{1,30}$", str(k)):
            out["diff"][str(k)] = {str(x)[:12]: _int(y, 0, 10**6) for x, y in list(v.items())[:8] if isinstance(y, (int, float))}
    days = c.get("days") if isinstance(c.get("days"), dict) else {}
    for k in sorted([d for d in days if _DAY_RE.match(str(d))])[-90:]:
        out["days"][str(k)] = _int(days[k], 0, 86400)
    return out


def merge_progress(server, client, max_star_jump=5000):
    """
    Combine what the server has with what a phone sends, so playing on two devices never loses progress.
    stars: highest wins (with a sanity cap) | streak: the more recent day wins | per game: the side with more answers wins |
    days of play: highest minutes per day wins.
    """
    s, c = clean_progress(server), clean_progress(client)
    out = {"stars": min(max(s["stars"], c["stars"]), s["stars"] + max_star_jump)}
    a, b = s["streak"], c["streak"]
    out["streak"] = a if (a["last"], a["n"]) >= (b["last"], b["n"]) else b
    out["stats"], out["diff"] = {}, {}
    for g in set(s["stats"]) | set(c["stats"]):
        sa, sb = s["stats"].get(g), c["stats"].get(g)
        tot = lambda x: (x["r"] + x["w"]) if x else -1
        pick_c = tot(sb) > tot(sa)
        out["stats"][g] = sb if pick_c else sa
        d = (c if pick_c else s)["diff"].get(g) or (s if pick_c else c)["diff"].get(g)
        if d:
            out["diff"][g] = d
    days = dict(s["days"])
    for k, v in c["days"].items():
        days[k] = max(days.get(k, 0), v)
    out["days"] = {k: days[k] for k in sorted(days)[-90:]}
    return out


class _Limiter:
    """Tiny in-memory 'too many tries' guard (resets on restart, which is fine for PIN guessing)."""
    def __init__(self, limit, seconds):
        self.limit, self.seconds, self.hits, self.lock = limit, seconds, {}, threading.Lock()

    def blocked(self, key):
        now = time.time()
        with self.lock:
            xs = [t for t in self.hits.get(key, []) if now - t < self.seconds]
            self.hits[key] = xs
            return len(xs) >= self.limit

    def add(self, key):
        with self.lock:
            self.hits.setdefault(key, []).append(time.time())
            if len(self.hits) > 5000:
                for k in list(self.hits)[:1000]:
                    self.hits.pop(k, None)

    def clear(self, key):
        with self.lock:
            self.hits.pop(key, None)


def make_kid_token(jwt, secret, pid, parent_id, days=60):
    exp = datetime.now(timezone.utc) + timedelta(days=days)
    return jwt.encode({"typ": "kid", "kid": int(pid), "par": int(parent_id), "exp": exp}, secret, algorithm="HS256")


def read_kid_token(jwt, secret, token):
    try:
        d = jwt.decode(token, secret, algorithms=["HS256"])
        return (int(d["kid"]), int(d["par"])) if d.get("typ") == "kid" else None
    except Exception:
        return None


# ----------------------------------------------------------------- web part (registered once, from main.py)
def setup(g):
    from fastapi import Request, HTTPException, Depends
    from pydantic import BaseModel
    from sqlalchemy import Column, Integer, String, Text

    app, Base, engine, get_db, User = g["app"], g["Base"], g["engine"], g["get_db"], g["User"]
    jwt, SECRET_KEY = g["jwt"], g["SECRET_KEY"]
    decode_token, hash_password, verify_password = g["decode_token"], g["hash_password"], g["verify_password"]
    verify_admin, now_str = g["verify_admin"], g["now_str"]

    class KidFamily(Base):
        __tablename__ = "kid_families"
        id             = Column(Integer, primary_key=True, index=True)
        parent_user_id = Column(Integer, unique=True, index=True)
        code           = Column(String, unique=True, index=True)       # family code a child types with their nickname + PIN
        created_at     = Column(String)

    class KidProfile(Base):
        __tablename__ = "kid_profiles"
        id             = Column(Integer, primary_key=True, index=True)
        parent_user_id = Column(Integer, index=True)
        nickname       = Column(String)
        avatar         = Column(String)
        band           = Column(String, default="nursery")
        pin_hash       = Column(String, nullable=True)
        stars          = Column(Integer, default=0)
        streak_n       = Column(Integer, default=0)
        streak_last    = Column(String, nullable=True)
        minutes_limit  = Column(Integer, default=0)
        lang           = Column(String, nullable=True)
        data           = Column(Text, nullable=True)                   # JSON: stats / diff / days
        data_at        = Column(String, nullable=True)
        created_at     = Column(String)
        last_active    = Column(String, index=True, nullable=True)

    try:
        Base.metadata.create_all(bind=engine, checkfirst=True)
        print("[DB] kids tables created/verified [OK]")
    except Exception as e:
        print(f"[DB ERROR - kids create_all] {e}")

    login_by_ip, login_by_child = _Limiter(25, 900), _Limiter(5, 900)

    class ProfileIn(BaseModel):
        nickname: str
        avatar: str = ""
        band: str = "nursery"
        pin: str = ""

    class ProfilePatch(BaseModel):
        nickname: str = ""
        avatar: str = ""
        band: str = ""
        pin: str = ""
        lang: str = ""
        minutes_limit: int = -1

    class KidLoginIn(BaseModel):
        family_code: str
        nickname: str
        pin: str

    class SyncIn(BaseModel):
        progress: dict

    # ---- who is calling? ----
    def bearer(request):
        a = request.headers.get("authorization") or ""
        return a[7:].strip() if a.lower().startswith("bearer ") else ""

    def parent_user(request, db):
        uname = decode_token(bearer(request)) if bearer(request) else None
        user = db.query(User).filter(User.username == uname).first() if uname else None
        if not user:
            raise HTTPException(401, "Please log in again")
        try:
            g["_v3_block_if_suspended"]("hub", user.username)
        except HTTPException:
            raise
        except Exception:
            pass
        return user

    def own_profile(pid, parent_id, db):
        p = db.query(KidProfile).filter(KidProfile.id == pid, KidProfile.parent_user_id == parent_id).first()
        if not p:
            raise HTTPException(404, "Child not found")
        return p

    def caller_profile(request, db, pid=None):
        """A child's own token, or a signed-in parent naming one of their children."""
        tok = bearer(request)
        kid = read_kid_token(jwt, SECRET_KEY, tok) if tok else None
        if kid:
            return own_profile(kid[0], kid[1], db)
        user = parent_user(request, db)
        if not pid:
            raise HTTPException(400, "Choose a child first")
        return own_profile(int(pid), user.id, db)

    # ---- shapes sent to the app (same field names the kids app already uses) ----
    def progress_of(p):
        try:
            d = json.loads(p.data or "{}")
        except Exception:
            d = {}
        return {"stars": p.stars or 0, "streak": {"last": p.streak_last or "", "n": p.streak_n or 0},
                "stats": d.get("stats", {}), "diff": d.get("diff", {}), "days": d.get("days", {})}

    def out(p):
        o = progress_of(p)
        o.update({"id": p.id, "name": p.nickname, "av": p.avatar, "level": p.band or "nursery",
                  "limit": p.minutes_limit or 0, "lang": p.lang or "", "has_pin": bool(p.pin_hash)})
        return o

    def family_for(user, db):
        fam = db.query(KidFamily).filter(KidFamily.parent_user_id == user.id).first()
        if not fam:
            for _ in range(10):
                code = new_family_code()
                if not db.query(KidFamily).filter(KidFamily.code == code).first():
                    break
            fam = KidFamily(parent_user_id=user.id, code=code, created_at=now_str())
            db.add(fam)
            db.commit()
        return fam

    def kid_login_payload(p):
        return {"token": make_kid_token(jwt, SECRET_KEY, p.id, p.parent_user_id), "profile": out(p)}

    # ================= parent routes =================
    @app.get("/kids/family")
    def kids_family(request: Request, db=Depends(get_db)):
        user = parent_user(request, db)
        fam = family_for(user, db)
        kids = db.query(KidProfile).filter(KidProfile.parent_user_id == user.id).all()
        return {"family_code": fam.code, "children": [out(k) for k in kids], "max_children": MAX_CHILDREN}

    @app.post("/kids/profiles")
    def kids_add(data: ProfileIn, request: Request, db=Depends(get_db)):
        user = parent_user(request, db)
        name = clean_nick(data.nickname)
        if not name:
            raise HTTPException(400, "Nickname: 1-16 letters or numbers")
        kids = db.query(KidProfile).filter(KidProfile.parent_user_id == user.id).all()
        if len(kids) >= MAX_CHILDREN:
            raise HTTPException(400, f"You can add up to {MAX_CHILDREN} children")
        if any((k.nickname or "").lower() == name.lower() for k in kids):
            raise HTTPException(400, "You already have a child with that nickname")
        if data.pin and not valid_pin(data.pin):
            raise HTTPException(400, "The PIN must be 4 digits")
        family_for(user, db)
        p = KidProfile(parent_user_id=user.id, nickname=name, avatar=clean_avatar(data.avatar), band=clean_band(data.band),
                       pin_hash=hash_password(data.pin) if data.pin else None, stars=0, streak_n=0, minutes_limit=0,
                       data="{}", created_at=now_str(), last_active=now_str())
        db.add(p)
        db.commit()
        db.refresh(p)
        return out(p)

    @app.put("/kids/profiles/{pid}")
    def kids_edit(pid: int, data: ProfilePatch, request: Request, db=Depends(get_db)):
        user = parent_user(request, db)
        p = own_profile(pid, user.id, db)
        if data.nickname:
            name = clean_nick(data.nickname)
            if not name:
                raise HTTPException(400, "Nickname: 1-16 letters or numbers")
            if any(k.id != p.id and (k.nickname or "").lower() == name.lower()
                   for k in db.query(KidProfile).filter(KidProfile.parent_user_id == user.id).all()):
                raise HTTPException(400, "You already have a child with that nickname")
            p.nickname = name
        if data.avatar:
            p.avatar = clean_avatar(data.avatar)
        if data.band:
            p.band = clean_band(data.band, p.band or "nursery")
        if data.pin:
            if not valid_pin(data.pin):
                raise HTTPException(400, "The PIN must be 4 digits")
            p.pin_hash = hash_password(data.pin)
            login_by_child.clear(f"{user.id}:{(p.nickname or '').lower()}")
        if data.lang:
            p.lang = data.lang[:5]
        if data.minutes_limit >= 0:
            p.minutes_limit = min(data.minutes_limit, 240)
        db.commit()
        return out(p)

    @app.delete("/kids/profiles/{pid}")
    def kids_delete(pid: int, request: Request, db=Depends(get_db)):
        user = parent_user(request, db)
        p = own_profile(pid, user.id, db)
        db.delete(p)
        db.commit()
        return {"ok": True}

    @app.post("/kids/profiles/{pid}/open")
    def kids_open(pid: int, request: Request, db=Depends(get_db)):
        """A parent who is signed in on this device lets the child in by tapping their avatar (no PIN needed)."""
        user = parent_user(request, db)
        p = own_profile(pid, user.id, db)
        p.last_active = now_str()
        db.commit()
        return kid_login_payload(p)

    @app.get("/kids/profiles/{pid}/report")
    def kids_report(pid: int, request: Request, db=Depends(get_db)):
        user = parent_user(request, db)
        p = own_profile(pid, user.id, db)
        o = out(p)
        today = datetime.now(timezone.utc) + timedelta(hours=1)          # Nigerian date
        week = []
        for i in range(6, -1, -1):
            d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
            week.append({"date": d, "minutes": round((o["days"].get(d, 0)) / 60)})
        games = []
        for gid, s in o["stats"].items():
            tot = s["r"] + s["w"]
            games.append({"game": gid, "answered": tot, "accuracy": round(100 * s["r"] / tot) if tot else None, "minutes": round(s["s"] / 60)})
        games.sort(key=lambda x: -x["answered"])
        return {"profile": o, "last_7_days": week, "games": games,
                "minutes_today": next((w["minutes"] for w in week if w["date"] == today.strftime("%Y-%m-%d")), 0)}

    # ================= child routes =================
    @app.post("/kids/login")
    def kids_login(data: KidLoginIn, request: Request, db=Depends(get_db)):
        ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() or (request.client.host if request.client else "?")
        code, nick = (data.family_code or "").strip().upper(), (data.nickname or "").strip().lower()
        key = f"{code}:{nick}"
        if login_by_ip.blocked(ip) or login_by_child.blocked(key):
            raise HTTPException(429, "Too many tries. Ask a grown-up and try again in a little while.")
        fam = db.query(KidFamily).filter(KidFamily.code == code).first()
        kids = db.query(KidProfile).filter(KidProfile.parent_user_id == fam.parent_user_id).all() if fam else []
        p = next((k for k in kids if (k.nickname or "").lower() == nick), None)
        if not p or not p.pin_hash or not valid_pin(data.pin) or not verify_password(data.pin, p.pin_hash):
            login_by_ip.add(ip)
            login_by_child.add(key)
            raise HTTPException(401, "That did not work. Check the family code, name and PIN.")
        login_by_child.clear(key)
        p.last_active = now_str()
        db.commit()
        return kid_login_payload(p)

    @app.get("/kids/me")
    def kids_me(request: Request, pid: int = 0, db=Depends(get_db)):
        return out(caller_profile(request, db, pid or None))

    @app.put("/kids/sync")
    def kids_sync(data: SyncIn, request: Request, pid: int = 0, db=Depends(get_db)):
        """The app sends its saved progress; the server merges it with what it has and sends back the combined result."""
        p = caller_profile(request, db, pid or None)
        if len(json.dumps(data.progress)) > MAX_DATA_BYTES:
            raise HTTPException(413, "Progress is too big")
        merged = merge_progress(progress_of(p), data.progress)
        p.stars, p.streak_n, p.streak_last = merged["stars"], merged["streak"]["n"], merged["streak"]["last"]
        p.data = json.dumps({"stats": merged["stats"], "diff": merged["diff"], "days": merged["days"]})
        p.data_at = p.last_active = now_str()
        db.commit()
        return {"ok": True, "profile": out(p)}

    # ================= admin =================
    @app.get("/admin/kids/overview")
    def admin_kids_overview(db=Depends(get_db), admin_ok: bool = Depends(verify_admin)):
        now = datetime.now(timezone.utc)
        day, week = (now - timedelta(days=1)).isoformat(), (now - timedelta(days=7)).isoformat()
        kids = db.query(KidProfile).all()
        by_band = {}
        for k in kids:
            by_band[k.band or "nursery"] = by_band.get(k.band or "nursery", 0) + 1
        return {"families": db.query(KidFamily).count(), "children": len(kids),
                "children_by_age_group": by_band,
                "active_last_24h": sum(1 for k in kids if (k.last_active or "") >= day),
                "active_last_7_days": sum(1 for k in kids if (k.last_active or "") >= week),
                "total_stars": sum((k.stars or 0) for k in kids)}

    print("[KIDS] kids backend loaded [OK]")
