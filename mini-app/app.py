"""에소 피클 미니앱 백엔드.

화면(index.html)은 이 파일의 api/* 경로만 부르고, 에소 API는 이 파일만 부른다.
토큰은 DATA_DIR의 SQLite에만 두고 어떤 응답에도 넣지 않는다.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import sqlite3
import http.client
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, Response, request, send_from_directory

APP_VERSION = "1.2.0"
CLIENT_ID = "eso-pickle-app"
APP_CODE_GRANT = "urn:eso:oauth:grant-type:app-code"

TIMEOUT = 3.0  # 에소 API 하나를 기다리는 시간(초)
STATE_BUDGET = 2.0  # api/state 가 에소를 기다리는 시간(초). 갱신까지 합친 값이고 화면의 RETRY_MS(2.5초)보다 짧아야 한다
MAX_RESPONSE = 190_000  # 피클의 192KB 제한보다 조금 작게
MAX_PHOTO_BYTES = 140_000  # base64로 바꾸면 약 187KB
MAX_JSON_FROM_ESO = 1_000_000
PHOTO_KEY_SECONDS = 600  # 사진 주소는 10분짜리
LIST_BUDGET = 150_000
MAX_REASON_ITEMS = 11
MAX_REASON_LINES = 3
MAX_REASON_CHARS = 100
EXPIRY_MARGIN = 60

MSG = {
    "shared": "이 미니앱은 함께 쓸 수 없어요",
    "screen_only": "화면에서 직접 눌러 주세요.",
    "human_required": "수락은 에소 화면에서 직접 눌러 주세요.",
    "unauthorized": "에소 연결이 끊겼어요. 다시 연결해 주세요.",
    "eso_unreachable": "에소에 연결하지 못했어요",
    "invalid_request": "보낸 값이 맞지 않아요.",
    "not_found": "지금은 볼 수 없는 회원이에요.",
    "photo_gone": "사진 주소가 닫혔어요.",
    "server_error": "에소에 문제가 생겼어요. 잠시 뒤에 다시 해 주세요.",
}

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
HERE = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, static_folder=None)
_pool = ThreadPoolExecutor(max_workers=4)


# ---------------------------------------------------------------- 설정

def api_origin() -> str:
    return os.environ.get("ESO_API_ORIGIN", "https://api-production-92bc83a7.up.railway.app").rstrip("/")


def web_origin() -> str:
    """/oauth/* 는 웹 주소가 받는다."""
    return os.environ.get("ESO_WEB_ORIGIN", "https://www.aeso.love").rstrip("/")


def data_dir() -> str:
    d = os.environ.get("DATA_DIR") or os.path.join(HERE, "data")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------- 저장

SCHEMA = """
CREATE TABLE IF NOT EXISTS token (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  access TEXT NOT NULL, refresh TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reason (
  pos INTEGER PRIMARY KEY, recommendation_id TEXT NOT NULL, lines TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS photo (
  key TEXT PRIMARY KEY, url TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def db() -> sqlite3.Connection:
    con = sqlite3.connect(os.path.join(data_dir(), "eso.sqlite3"), timeout=8, isolation_level=None)
    con.executescript(SCHEMA)
    return con


def read_token(con):
    return con.execute("SELECT access, refresh, expires_at FROM token WHERE id = 1").fetchone()


def save_token(con, tok: dict) -> None:
    con.execute(
        "INSERT OR REPLACE INTO token (id, access, refresh, expires_at) VALUES (1, ?, ?, ?)",
        (tok["access_token"], tok["refresh_token"], time.time() + float(tok.get("expires_in", 3600))),
    )


def wipe(con) -> None:
    """연결이 끊겼을 때. 토큰과 함께 그 계정의 순서, 이유, 사진 주소도 지운다."""
    con.execute("DELETE FROM token")
    con.execute("DELETE FROM photo")
    con.execute("DELETE FROM reason")


def remember_photos(urls: list) -> list:
    """사진 주소를 저장하고 화면에 줄 짧은 key를 돌려준다."""
    urls = [u for u in urls if isinstance(u, str) and u]
    if not urls:
        return []
    now = time.time()
    keys = [secrets.token_urlsafe(9) for _ in urls]
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM photo WHERE expires_at < ?", (now,))
        con.executemany(
            "INSERT INTO photo (key, url, expires_at) VALUES (?, ?, ?)",
            [(k, u, now + PHOTO_KEY_SECONDS) for k, u in zip(keys, urls)],
        )
        con.execute("COMMIT")
    finally:
        con.close()
    return keys


# ---------------------------------------------------------------- 에소 API 부르기

class Unreachable(Exception):
    """에소가 3초 안에 답하지 않았거나 연결하지 못했다."""


class NotConnected(Exception):
    """토큰이 없거나 지워졌다."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


_kept = threading.local()  # 스레드마다 열어 둔 연결. _pool 의 스레드가 계속 살아 있어 다음 요청이 다시 쓴다


def _http_new(method: str, url: str, headers: dict, data, limit: int, timeout: float):
    """연결을 새로 맺어 한 번 부른다."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _opener.open(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read(limit + 1)
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read(limit + 1)


def _http(method: str, url: str, headers: dict, data, limit: int, timeout: float):
    """에소를 한 번 부른다. GET 은 열어 둔 연결을 다시 써서 TLS 연결을 매번 새로 맺지 않는다.

    쓰기 요청은 끊긴 연결에서 다시 보내면 두 번 처리될 수 있어 늘 새 연결로 보낸다.
    프록시를 거쳐야 하는 환경에서는 http.client 가 프록시를 모르므로 예전 방식대로 부른다.
    """
    u = urllib.parse.urlsplit(url)
    if method != "GET" or u.scheme not in ("http", "https") or not u.hostname \
            or (urllib.request.getproxies().get(u.scheme) and not urllib.request.proxy_bypass(u.hostname)):
        return _http_new(method, url, headers, data, limit, timeout)
    conns = _kept.__dict__.setdefault("conns", {})
    key = (u.scheme, u.netloc)
    target = (u.path or "/") + ("?" + u.query if u.query else "")
    for attempt in (0, 1):
        con = conns.get(key)
        reused = con is not None and con.sock is not None
        if con is None:
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            con = conns[key] = cls(u.netloc, timeout=timeout)
        con.timeout = timeout
        if con.sock is not None:
            con.sock.settimeout(timeout)
        try:
            con.request("GET", target, headers=headers)
            r = con.getresponse()
            body = r.read(limit + 1)
            out = r.status, r.getheader("Content-Type", "") or "", body
            if not r.isclosed():  # 다 읽지 않은 응답이 남은 연결은 다시 쓸 수 없다
                con.close()
            return out
        except TimeoutError:
            con.close()
            raise
        except (http.client.HTTPException, OSError):
            con.close()
            # 열어 둔 연결을 서버가 먼저 닫았을 수 있다. 그때만 새 연결로 한 번 더 부른다
            if not reused or attempt:
                raise


def fetch(method: str, url: str, headers=None, data=None, limit: int = MAX_JSON_FROM_ESO, until=None):
    """한 번 부른다. 전체 시간이 TIMEOUT을 넘으면 Unreachable."""
    return fetch_many([(method, url, headers or {}, data, limit)], until)[0]


def fetch_many(specs: list, until=None) -> list:
    """여러 개를 동시에 부른다. 하나라도 닿지 않으면 Unreachable.

    until(time.monotonic 기준 시각)을 주면 TIMEOUT 이 남았어도 그 시각까지만 기다린다.
    """
    timeout = TIMEOUT if until is None else min(TIMEOUT, until - time.monotonic())
    if timeout <= 0:
        raise Unreachable()
    futures = [_pool.submit(_http, *s, timeout) for s in specs]
    deadline = time.monotonic() + timeout
    out = []
    for f in futures:
        try:
            out.append(f.result(timeout=max(0.0, deadline - time.monotonic())))
        except Exception as e:  # 시간 초과, 연결 실패, 깨진 응답
            raise Unreachable() from e
    return out


def _json(body: bytes):
    try:
        return json.loads(body.decode("utf-8")) if body else None
    except (ValueError, UnicodeDecodeError):
        return None


def oauth_token(form: dict, until=None):
    """(status, json). 닿지 않으면 Unreachable."""
    status, _, body = fetch(
        "POST", web_origin() + "/oauth/token",
        {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        urllib.parse.urlencode(form).encode(), until=until,
    )
    return status, _json(body)


def _valid_token(j) -> bool:
    return isinstance(j, dict) and isinstance(j.get("access_token"), str) and isinstance(j.get("refresh_token"), str)


def refresh(used_access: str, until=None):
    """쓰기 잠금을 잡고 토큰을 다시 읽은 뒤 아직 끝나 있으면 한 번만 갱신한다.

    새 접속 토큰을 돌려준다. 갱신 토큰이 더는 통하지 않으면 토큰을 지우고 None.
    """
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = read_token(con)
        if row is None:
            con.execute("COMMIT")
            return None
        if row[0] != used_access and row[2] > time.time() + EXPIRY_MARGIN:
            con.execute("COMMIT")  # 다른 요청이 먼저 갱신했다
            return row[0]
        try:
            status, j = oauth_token({"client_id": CLIENT_ID, "grant_type": "refresh_token", "refresh_token": row[1]}, until)
        except Unreachable:
            con.execute("ROLLBACK")
            raise
        if status == 200 and _valid_token(j):
            save_token(con, j)
            con.execute("COMMIT")
            return j["access_token"]
        if status in (400, 401):
            wipe(con)
            con.execute("COMMIT")
            return None
        con.execute("ROLLBACK")
        raise Unreachable()
    finally:
        con.close()


def _is_unauthorized(res) -> bool:
    status, j = res
    return status == 401 or (isinstance(j, dict) and isinstance(j.get("error"), dict) and j["error"].get("code") == "unauthorized")


def eso(calls: list, until=None) -> list:
    """접속 토큰으로 /v1 을 부른다. calls 는 (method, path, body|None), 결과는 (status, json).

    둘 이상이면 동시에 부른다. unauthorized 가 오면 한 번 갱신해 다시 부르고,
    또 unauthorized 면 토큰을 지우고 NotConnected.
    until 을 주면 갱신과 다시 부르기를 합쳐 그 시각까지만 기다리고 넘으면 Unreachable.
    """
    con = db()
    try:
        row = read_token(con)
    finally:
        con.close()
    if row is None:
        raise NotConnected()
    access, refreshed = row[0], False
    if row[2] <= time.time() + EXPIRY_MARGIN:
        access, refreshed = refresh(access, until), True
        if access is None:
            raise NotConnected()

    def run(tok, subset):
        specs = []
        for method, path, body in subset:
            headers = {"Authorization": "Bearer " + tok, "Accept": "application/json"}
            data = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body).encode()
            specs.append((method, api_origin() + "/v1" + path, headers, data, MAX_JSON_FROM_ESO))
        return [(s, _json(b)) for s, _, b in fetch_many(specs, until)]

    results = run(access, calls)
    bad = [i for i, r in enumerate(results) if _is_unauthorized(r)]
    if not bad:
        return results
    if not refreshed:
        access = refresh(access, until)
        if access is None:
            raise NotConnected()
        again = run(access, [calls[i] for i in bad])
        for i, r in zip(bad, again):
            results[i] = r
        if not any(_is_unauthorized(r) for r in again):
            return results
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        wipe(con)
        con.execute("COMMIT")
    finally:
        con.close()
    raise NotConnected()


# ---------------------------------------------------------------- 응답

def reply(obj, status: int = 200) -> Response:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return Response(body, status=status, mimetype="application/json")


def err(status: int, code: str, message=None, **extra) -> Response:
    e = {"code": code, "message": message or MSG.get(code, MSG["server_error"])}
    e.update(extra)
    return reply({"error": e}, status)


def passthrough(res) -> Response:
    """에소가 준 오류를 code, message 와 화면이 쓰는 값만 골라 그대로 전한다."""
    status, j = res
    e = j.get("error") if isinstance(j, dict) else None
    if not isinstance(e, dict) or not isinstance(e.get("code"), str):
        return err(502, "server_error")
    extra = {k: e[k] for k in ("retry_at", "like_id") if isinstance(e.get(k), str)}
    msg = e.get("message") if isinstance(e.get("message"), str) else None
    return err(status if 400 <= status < 600 else 502, e["code"], msg, **extra)


def ok(res) -> bool:
    return 200 <= res[0] < 300


@app.errorhandler(NotConnected)
def _not_connected(_):
    return err(401, "unauthorized")


@app.errorhandler(Unreachable)
def _unreachable(_):
    return err(502, "eso_unreachable")


@app.errorhandler(404)
def _404(_):
    return err(404, "not_found")


@app.errorhandler(405)
def _405(_):
    return err(405, "invalid_request")


@app.errorhandler(Exception)
def _500(_):
    return err(500, "server_error")


# X-User-Role 규칙. api/load 말고 모든 api 경로가 먼저 본다.
NO_HEADER_OK = {"connect", "reasons"}  # 피클의 mini-app call 이 부르는 두 경로
UNGATED = {"load", "index"}


@app.before_request
def gate():
    if request.endpoint is None or request.endpoint in UNGATED:
        return None
    role = request.headers.get("X-User-Role")
    if role is None:
        role = os.environ.get("ESO_DEV_ROLE")  # 개발용. 피클에서는 설정하지 않는다
    if role is None:
        if request.endpoint in NO_HEADER_OK:
            return None
        return err(403, "screen_only")
    if role.strip().lower() != "owner":
        return reply({"owner": False, "error": {"code": "shared", "message": MSG["shared"]}}, 403)
    return None


@app.after_request
def finish(resp: Response) -> Response:
    resp.headers["Cache-Control"] = "no-store"
    if not resp.direct_passthrough and resp.content_length and resp.content_length > MAX_RESPONSE:
        small = err(500, "server_error")
        small.headers["Cache-Control"] = "no-store"
        return small
    return resp


# ---------------------------------------------------------------- 사람 모양 고르기

def _summary(p: dict) -> dict:
    """화면에 줄 항목만 고른다. 연락처는 여기서 절대 넣지 않는다."""
    out = {}
    for k in ("recommendation_id", "number", "nickname", "age", "region", "height_cm", "hobbies", "religion", "my_like"):
        if p.get(k) is not None:
            out[k] = p[k]
    return out


def _written(p: dict) -> dict:
    w = p.get("written_by_member")
    if not isinstance(w, dict):
        return {"intro": "", "answers": []}
    answers = [
        {"question": str(a.get("question", "")), "answer": str(a.get("answer", ""))}
        for a in (w.get("answers") or []) if isinstance(a, dict)
    ]
    return {"intro": str(w.get("intro") or ""), "answers": answers}


def _load_reasons() -> list:
    con = db()
    try:
        rows = con.execute("SELECT recommendation_id, lines FROM reason ORDER BY pos").fetchall()
    finally:
        con.close()
    return [(rid, json.loads(lines)) for rid, lines in rows]


def _fit(obj: dict, lists: list) -> dict:
    """응답이 한도를 넘으면 가장 긴 목록의 끝에서부터 뺀다."""
    while len(json.dumps(obj, ensure_ascii=False).encode()) > LIST_BUDGET:
        longest = max(lists, key=lambda k: len(obj[k]))
        if not obj[longest]:
            break
        obj[longest].pop()
        obj["more"] = True
    return obj


# ---------------------------------------------------------------- 경로

@app.get("/")
def index():
    """개발할 때 화면을 같이 내려 준다. 피클에서는 피클이 index.html 을 직접 연다."""
    return send_from_directory(HERE, "index.html")


@app.get("/api/load")
def load():
    return reply({"app": "eso"})


@app.get("/api/state")
def state():
    con = db()
    try:
        has = read_token(con) is not None
    finally:
        con.close()
    if not has:
        return reply({"owner": True, "connected": False})
    try:
        # 화면은 이 요청을 2.5초에 끊고 답이 없으면 신뢰 전으로 본다. 에소가 느려도 그 전에 reachable: false 로 답한다
        # 추천 목록을 함께 받아 둔다. 화면이 상태를 본 뒤 목록을 따로 부르는 왕복 한 번을 줄인다
        res, daily_res, latest_res = eso(
            [("GET", "/me", None), ("GET", "/daily", None), ("GET", "/searches/latest", None)],
            time.monotonic() + STATE_BUDGET,
        )
    except NotConnected:
        return reply({"owner": True, "connected": False})
    except Unreachable:
        return reply({"owner": True, "connected": True, "reachable": False})
    if not ok(res) or not isinstance(res[1], dict):
        e = res[1].get("error") if isinstance(res[1], dict) else None
        out = {"owner": True, "connected": True, "reachable": False}
        if isinstance(e, dict) and isinstance(e.get("message"), str):
            out["message"] = e["message"]
        return reply(out)
    me = res[1]
    out = {
        "owner": True, "connected": True, "reachable": True,
        "status": me.get("status"), "next_step": me.get("next_step"),
        "inbox_new": me.get("inbox_new", 0),
    }
    # 가입을 마친 회원이고 목록을 제대로 받았을 때만 싣는다. 아니면 화면이 api/people 을 따로 부른다
    if me.get("status") not in ("joining", "paused") and _people_bad(daily_res, latest_res) is None:
        out["people"] = _people(daily_res, latest_res)
    return reply(out)


@app.post("/api/connect")
def connect():
    body = request.get_json(silent=True)
    code = body.get("code") if isinstance(body, dict) else None
    if not isinstance(code, str) or not (0 < len(code) <= 300):
        return reply({"connected": False, "error": {"code": "invalid_request", "message": MSG["invalid_request"]}}, 400)
    try:
        status, j = oauth_token({"client_id": CLIENT_ID, "grant_type": APP_CODE_GRANT, "code": code})
    except Unreachable:
        return reply({"connected": False, "error": {"code": "eso_unreachable", "message": MSG["eso_unreachable"]}}, 502)
    if status != 200 or not _valid_token(j):
        code_ = j.get("error") if isinstance(j, dict) and isinstance(j.get("error"), str) else "server_error"
        desc = j.get("error_description") if isinstance(j, dict) and isinstance(j.get("error_description"), str) else MSG["server_error"]
        return reply({"connected": False, "error": {"code": code_, "message": desc}}, 400 if 400 <= status < 500 else 502)
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        wipe(con)
        save_token(con, j)
        # 실제 피클에서 mini-app call 에 헤더가 어떻게 오는지 확인하려고 값만 적어 둔다
        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('connect_role', ?)",
                    (json.dumps(request.headers.get("X-User-Role")),))
        con.execute("COMMIT")
    finally:
        con.close()
    return reply({"connected": True})


@app.post("/api/reasons")
def reasons():
    body = request.get_json(silent=True)
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list) or len(items) > MAX_REASON_ITEMS:
        return err(400, "invalid_request")
    rows, seen = [], set()
    for it in items:
        rid = it.get("recommendation_id") if isinstance(it, dict) else None
        lines = it.get("reasons", []) if isinstance(it, dict) else None
        if not isinstance(rid, str) or not ID_RE.match(rid) or rid in seen:
            return err(400, "invalid_request")
        if not isinstance(lines, list) or len(lines) > MAX_REASON_LINES:
            return err(400, "invalid_request")
        if any(not isinstance(x, str) or len(x) > MAX_REASON_CHARS for x in lines):
            return err(400, "invalid_request")
        seen.add(rid)
        rows.append((len(rows), rid, json.dumps([x.strip() for x in lines if x.strip()], ensure_ascii=False)))
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        if read_token(con) is None:
            con.execute("COMMIT")
            raise NotConnected()
        con.execute("DELETE FROM reason")
        con.executemany("INSERT INTO reason (pos, recommendation_id, lines) VALUES (?, ?, ?)", rows)
        con.execute("COMMIT")
    finally:
        con.close()
    return reply({"saved": len(rows)})


@app.get("/api/people")
def people():
    daily_res, latest_res = eso([("GET", "/daily", None), ("GET", "/searches/latest", None)])
    bad = _people_bad(daily_res, latest_res)
    if bad is not None:
        return passthrough(bad)
    return reply(_people(daily_res, latest_res))


def _people_bad(daily_res, latest_res):
    """추천 목록을 만들 수 없게 하는 응답. 없으면 None. 404 는 아직 없다는 뜻이라 괜찮다."""
    for res in (daily_res, latest_res):
        if not ok(res) and res[0] != 404:
            return res
    return None


def _people(daily_res, latest_res) -> dict:
    saved = _load_reasons()
    why = dict(saved)
    order = {rid: i for i, (rid, _) in enumerate(saved)}

    daily = None
    d = daily_res[1].get("person") if ok(daily_res) and isinstance(daily_res[1], dict) else None
    if isinstance(d, dict):
        daily = _summary(d)
        daily["photo"] = (remember_photos((d.get("photos") or [])[:1]) or [None])[0]
        daily["reasons"] = why.get(d.get("recommendation_id"), [])

    found = latest_res[1].get("people") if ok(latest_res) and isinstance(latest_res[1], dict) else None
    found = [p for p in (found or []) if isinstance(p, dict)][:10]
    keys = remember_photos([p.get("photo_url") or "" for p in found])
    key_iter = iter(keys)
    cards = []
    for p in found:
        c = _summary(p)
        c["photo"] = next(key_iter, None) if p.get("photo_url") else None
        c["reasons"] = why.get(p.get("recommendation_id"), [])
        cards.append(c)
    picked = sum(1 for c in cards if c.get("recommendation_id") in order)
    cards.sort(key=lambda c: (order.get(c.get("recommendation_id"), len(order)), c.get("number") or 0))
    return _fit({"daily": daily, "people": cards, "picked": picked}, ["people"])


@app.get("/api/people/<rid>")
def person(rid: str):
    if not ID_RE.match(rid):
        return err(404, "not_found")
    res = eso([("GET", "/recommendations/" + rid, None)])[0]
    if not ok(res) or not isinstance(res[1], dict):
        return passthrough(res)
    p = res[1]
    out = _summary(p)
    out.update(_written(p))
    out["photos"] = remember_photos((p.get("photos") or [])[:3])
    out["reasons"] = dict(_load_reasons()).get(p.get("recommendation_id"), [])
    return reply(out)


def _contact(m: dict) -> str | None:
    """연결된 상대가 고른 연락처를 화면에 보일 글로 바꾼다. 휴대폰 번호는 그대로, 아이디는 종류를 앞에 붙인다."""
    c = m.get("contact") if isinstance(m.get("contact"), dict) else {}
    value = c.get("value")
    if not isinstance(value, str) or not value:
        return m.get("phone")  # 예전 서버는 phone 만 준다
    if c.get("kind") == "kakao":
        return "카카오톡 아이디 " + value
    if c.get("kind") == "instagram":
        return "인스타그램 @" + value
    return value


def _match(m: dict) -> dict:
    person_ = m.get("person") if isinstance(m.get("person"), dict) else {}
    out = _summary(person_)
    out.update(_written(person_))
    out["nickname"] = m.get("nickname") or out.get("nickname")
    out["phone"] = _contact(m)  # 화면은 이 글을 그대로 보여 준다
    out["matched_at"] = m.get("matched_at")
    out["photos"] = remember_photos((m.get("photos") or [])[:3])
    return out


@app.get("/api/inbox")
def inbox():
    inbox_res, matches_res = eso([("GET", "/inbox", None), ("GET", "/matches", None)])
    for res in (inbox_res, matches_res):
        if not ok(res) or not isinstance(res[1], dict):
            return passthrough(res)
    likes, new_match = [], {}
    for it in inbox_res[1].get("items") or []:
        if not isinstance(it, dict) or not isinstance(it.get("id"), str):
            continue
        if it.get("kind") == "matched":
            m = it.get("match") if isinstance(it.get("match"), dict) else {}
            if it.get("is_new"):  # 아직 알리지 않은 연결 소식. 아래 연결된 사람 목록의 같은 사람에게 붙인다
                new_match.setdefault((_contact(m), m.get("matched_at")), it["id"])
            continue
        if it.get("kind") != "like_received" or len(likes) >= 20:
            continue
        p = it.get("person") if isinstance(it.get("person"), dict) else {}
        like = _summary(p)  # 수락하기 전이므로 연락처가 없다
        like.update(_written(p))
        like.update({"id": it["id"], "like_id": it.get("like_id"), "is_new": bool(it.get("is_new")),
                     "photos": remember_photos((it.get("photos") or [])[:3])})
        likes.append(like)
    matches = []
    for m in (matches_res[1].get("items") or [])[:20]:
        if not isinstance(m, dict):
            continue
        row = _match(m)
        inbox_id = new_match.pop((_contact(m), m.get("matched_at")), None)
        if inbox_id:
            row["inbox_id"] = inbox_id
        matches.append(row)
    out = _fit({"new_count": inbox_res[1].get("new_count", 0), "new_ids": [], "likes": likes, "matches": matches},
               ["likes", "matches"])
    # 화면은 new_ids 를 모두 알렸다고 표시한다. 그래서 이 답에 실려 화면에 그려지는 소식만 넣는다(잘려 나간 것은 뺀다)
    out["new_ids"] = ([x["id"] for x in out["likes"] if x.get("is_new")]
                      + [x["inbox_id"] for x in out["matches"] if x.get("inbox_id")])
    return reply(out)


@app.post("/api/inbox/<item_id>/shown")
def shown(item_id: str):
    if not ID_RE.match(item_id):
        return err(404, "not_found")
    res = eso([("POST", "/inbox/" + item_id + "/shown", None)])[0]
    if not ok(res):
        return passthrough(res)
    return reply({"shown": True})


@app.post("/api/likes")
def send_like():
    body = request.get_json(silent=True)
    rid = body.get("recommendation_id") if isinstance(body, dict) else None
    if not isinstance(rid, str) or not ID_RE.match(rid):
        return err(400, "invalid_request")
    res = eso([("POST", "/likes", {"recommendation_id": rid})])[0]
    if not ok(res) or not isinstance(res[1], dict):
        return passthrough(res)
    j = res[1]
    return reply({"like_id": j.get("like_id"), "status": j.get("status"), "already_sent": bool(j.get("already_sent"))})


@app.post("/api/likes/<like_id>/answer")
def answer(like_id: str):
    body = request.get_json(silent=True)
    ans = body.get("answer") if isinstance(body, dict) else None
    if not ID_RE.match(like_id):
        return err(404, "not_found")
    if ans not in ("accept", "decline"):
        return err(400, "invalid_request")
    if ans == "accept" and os.environ.get("ESO_APP_ACCEPT", "on").lower() == "off":
        # 피클의 mini-app call 을 화면과 구분하지 못한다고 확인되면 이 값으로 미니앱의 수락을 끈다
        return err(403, "human_required")
    res = eso([("POST", "/likes/" + like_id + "/answer", {"answer": ans})])[0]
    if not ok(res) or not isinstance(res[1], dict):
        return passthrough(res)
    out = {"status": res[1].get("status")}
    if isinstance(res[1].get("match"), dict):
        out["match"] = _match(res[1]["match"])
    return reply(out)


@app.get("/api/me")
def me():
    res = eso([("GET", "/me/profile", None)])[0]
    if not ok(res) or not isinstance(res[1], dict):
        return passthrough(res)
    j = res[1]
    p = j.get("profile") if isinstance(j.get("profile"), dict) else {}
    region = " ".join(x for x in (p.get("region_sido"), p.get("region_detail")) if x) or None
    out = {
        "nickname": p.get("nickname"), "age": j.get("age"), "gender": j.get("gender"),
        "region": region, "height_cm": p.get("height_cm"), "want": p.get("want"),
        "hobbies": p.get("hobbies") or [], "religion": p.get("religion"), "intro": p.get("intro") or "",
        "photos": remember_photos((j.get("photos") or [])[:3]),
        "published": j.get("published_version") is not None,
        "unpublished": j.get("published_version") is not None and j.get("version") != j.get("published_version"),
    }
    return reply(out)


def _allowed_photo_url(url: str) -> bool:
    """에소 서버의 /p/ 주소만 연다."""
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    origins = {api_origin(), web_origin()}
    return f"{u.scheme}://{u.netloc}" in origins and u.path.startswith("/p/")


@app.get("/api/photo/<key>")
def photo(key: str):
    if not ID_RE.match(key):
        return err(404, "photo_gone")
    con = db()
    try:
        if read_token(con) is None:
            raise NotConnected()
        row = con.execute("SELECT url FROM photo WHERE key = ? AND expires_at > ?", (key, time.time())).fetchone()
    finally:
        con.close()
    if row is None or not _allowed_photo_url(row[0]):
        return err(404, "photo_gone")
    url = row[0] + ("&" if "?" in row[0] else "?") + "size=small"
    status, ctype, body = fetch("GET", url, {"Accept": "image/jpeg"}, None, MAX_PHOTO_BYTES)
    if status != 200:
        if 400 <= status < 500:
            con = db()
            try:
                con.execute("DELETE FROM photo WHERE key = ?", (key,))
            finally:
                con.close()
            return err(404, "photo_gone")
        return err(502, "eso_unreachable")
    ctype = ctype.split(";")[0].strip().lower()
    if len(body) > MAX_PHOTO_BYTES or ctype not in ("image/jpeg", "image/png", "image/webp"):
        return err(502, "server_error")
    return reply({"type": ctype, "data": base64.b64encode(body).decode("ascii")})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5050")))
