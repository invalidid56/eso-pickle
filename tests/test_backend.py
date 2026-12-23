import base64
import json
import threading
import time

import pytest

from conftest import MEMBER, OWNER, backend, person, sqlite_db, stored_token

LIMIT = 192 * 1024


def code(r):
    return r.get_json()["error"]["code"]


# ---------------------------------------------------------------- 헤더 규칙

SCREEN_ROUTES = [
    ("GET", "/api/state"), ("GET", "/api/people"), ("GET", "/api/people/r1"), ("GET", "/api/inbox"),
    ("POST", "/api/inbox/i1/shown"), ("POST", "/api/likes"), ("POST", "/api/likes/l1/answer"),
    ("GET", "/api/me"), ("GET", "/api/photo/k1"),
]


def test_load_is_fixed_and_needs_no_header(client):
    for h in ({}, OWNER, MEMBER):
        r = client.get("/api/load", headers=h)
        assert r.status_code == 200 and r.get_json() == {"app": "eso"}


@pytest.mark.parametrize("method,path", SCREEN_ROUTES)
def test_no_header_is_rejected_on_screen_routes(connected, fake, method, path):
    r = connected.open(path, method=method, json={"recommendation_id": "r1", "answer": "accept"})
    assert r.status_code == 403 and code(r) == "screen_only"
    assert fake.calls == []


@pytest.mark.parametrize("method,path", SCREEN_ROUTES + [("POST", "/api/connect"), ("POST", "/api/reasons")])
def test_member_is_rejected_everywhere(connected, fake, method, path):
    fake.codes.add("ac_new")
    r = connected.open(path, method=method, headers=MEMBER, json={"code": "ac_new", "items": []})
    assert r.status_code == 403 and code(r) == "shared"
    assert r.get_json()["owner"] is False
    assert fake.calls == []
    assert "ac_new" in fake.codes  # 코드를 쓰지 않았다


def test_unknown_role_is_treated_as_not_owner(connected):
    r = connected.get("/api/state", headers={"X-User-Role": "viewer"})
    assert r.status_code == 403 and code(r) == "shared"


def test_no_header_allows_only_connect_and_reasons(client, fake):
    assert client.post("/api/connect", json={"code": "ac_good"}).get_json() == {"connected": True}
    r = client.post("/api/reasons", json={"items": [{"recommendation_id": "r1", "reasons": ["매주 산에 가요."]}]})
    assert r.status_code == 200 and r.get_json() == {"saved": 1}


def test_like_and_accept_need_screen_header(connected, fake):
    fake.routes[("POST", "/v1/likes")] = (200, {"like_id": "l9", "status": "pending", "already_sent": False})
    fake.routes[("POST", "/v1/likes/l1/answer")] = (200, {"status": "accepted"})
    assert connected.post("/api/likes", json={"recommendation_id": "r1"}).status_code == 403
    assert connected.post("/api/likes/l1/answer", json={"answer": "accept"}).status_code == 403
    assert connected.post("/api/likes/l1/answer", json={"answer": "decline"}).status_code == 403
    assert fake.calls == []
    assert connected.post("/api/likes", json={"recommendation_id": "r1"}, headers=OWNER).status_code == 200
    assert len(fake.calls) == 1


# ---------------------------------------------------------------- 연결

def test_state_before_connect(client, fake):
    r = client.get("/api/state", headers=OWNER)
    assert r.get_json() == {"owner": True, "connected": False}
    assert fake.calls == []


def test_connect_exchanges_code_and_hides_token(client, fake):
    r = client.post("/api/connect", json={"code": "ac_good"})
    assert r.status_code == 200 and r.get_json() == {"connected": True}
    method, path, body = fake.calls[0]
    assert (method, path) == ("POST", "/oauth/token")
    assert "client_id=eso-pickle-app" in body and "grant_type=urn%3Aeso%3Aoauth%3Agrant-type%3Aapp-code" in body
    assert "code=ac_good" in body
    tok = stored_token()
    assert tok[0].startswith("at") and tok[1].startswith("rt")
    s = client.get("/api/state", headers=OWNER)
    assert s.get_json() == {"owner": True, "connected": True, "reachable": True, "status": "active",
                            "next_step": "none", "inbox_new": 2,
                            "people": {"daily": None, "people": [], "picked": 0}}
    for resp in (r, s):
        assert "SECRET" not in resp.get_data(as_text=True)


def test_connect_with_bad_code(client, fake):
    r = client.post("/api/connect", json={"code": "ac_used"})
    assert r.status_code == 400
    assert r.get_json()["connected"] is False and code(r) == "invalid_grant"
    assert stored_token() is None
    assert client.post("/api/connect", json={}).status_code == 400
    assert client.post("/api/connect", data="x").status_code == 400


def test_reconnect_clears_reasons(connected, fake):
    connected.post("/api/reasons", json={"items": [{"recommendation_id": "r1", "reasons": ["a"]}]})
    fake.codes.add("ac_two")
    assert connected.post("/api/connect", json={"code": "ac_two"}).status_code == 200
    con = sqlite_db()
    assert con.execute("SELECT count(*) FROM reason").fetchone()[0] == 0
    con.close()


def test_connect_records_header_value(client):
    client.post("/api/connect", json={"code": "ac_good"})
    con = sqlite_db()
    assert con.execute("SELECT v FROM meta WHERE k='connect_role'").fetchone()[0] == "null"
    con.close()


def test_no_token_means_unauthorized(client, fake):
    for path in ("/api/people", "/api/inbox", "/api/me", "/api/photo/abc"):
        r = client.get(path, headers=OWNER)
        assert r.status_code == 401 and code(r) == "unauthorized"
    r = client.post("/api/reasons", json={"items": []})
    assert r.status_code == 401
    assert fake.calls == []


# ---------------------------------------------------------------- 토큰 갱신

def expire_token():
    con = sqlite_db()
    con.execute("UPDATE token SET expires_at = ?", (time.time() - 10,))
    con.commit()
    con.close()


def run_parallel(n, path="/api/state"):
    out = [None] * n

    def one(i):
        out[i] = backend.app.test_client().get(path, headers=OWNER)

    ts = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return out


def test_expired_token_is_refreshed_once_under_race(connected, fake):
    old = stored_token()
    expire_token()
    fake.refresh_delay = 0.3
    rs = run_parallel(8)
    assert [r.get_json().get("connected") for r in rs] == [True] * 8
    assert all(r.get_json()["reachable"] for r in rs)
    assert fake.refresh_calls == 1
    new = stored_token()
    assert new[0] != old[0] and new[1] != old[1]


def test_server_side_expiry_is_refreshed_once_under_race(connected, fake):
    fake.access.clear()  # 시계로는 살아 있지만 서버가 받지 않는다
    fake.refresh_delay = 0.2
    rs = run_parallel(6)
    assert [r.get_json().get("connected") for r in rs] == [True] * 6
    assert fake.refresh_calls == 1


def test_parallel_calls_in_one_request_refresh_once(connected, fake):
    fake.routes[("GET", "/v1/daily")] = (200, {"person": None, "question": None})
    fake.routes[("GET", "/v1/searches/latest")] = (200, {"count": 0, "sheet_url": None, "people": [], "without": []})
    fake.access.clear()
    r = connected.get("/api/people", headers=OWNER)
    assert r.status_code == 200
    assert fake.refresh_calls == 1


def test_unauthorized_twice_wipes_token(connected, fake):
    fake.reject_all = True
    r = connected.get("/api/people", headers=OWNER)
    assert r.status_code == 401 and code(r) == "unauthorized"
    assert stored_token() is None
    assert fake.refresh_calls == 1
    assert connected.get("/api/state", headers=OWNER).get_json() == {"owner": True, "connected": False}


def test_state_after_unauthorized_twice(connected, fake):
    fake.reject_all = True
    assert connected.get("/api/state", headers=OWNER).get_json() == {"owner": True, "connected": False}
    assert stored_token() is None


def test_dead_refresh_token_wipes_token(connected, fake):
    fake.access.clear()
    fake.refresh.clear()
    r = connected.get("/api/me", headers=OWNER)
    assert r.status_code == 401
    assert stored_token() is None


def test_unreachable_keeps_token(connected, fake, monkeypatch):
    monkeypatch.setattr(backend, "TIMEOUT", 0.3)
    fake.delay["/v1/me"] = 1.0
    t0 = time.monotonic()
    r = connected.get("/api/state", headers=OWNER)
    assert time.monotonic() - t0 < 0.8
    assert r.get_json() == {"owner": True, "connected": True, "reachable": False}
    fake.delay["/v1/daily"] = 1.0
    r = connected.get("/api/people", headers=OWNER)
    assert r.status_code == 502 and code(r) == "eso_unreachable"
    assert r.get_json()["error"]["message"] == "에소에 연결하지 못했어요"
    assert stored_token() is not None


def test_unreachable_during_refresh_keeps_token(connected, fake, monkeypatch):
    monkeypatch.setattr(backend, "TIMEOUT", 0.3)
    expire_token()
    fake.refresh_delay = 1.0
    r = connected.get("/api/me", headers=OWNER)
    assert r.status_code == 502
    assert stored_token() is not None


# ---------------------------------------------------------------- 추천

def setup_people(fake, n=10):
    fake.routes[("GET", "/v1/daily")] = (200, {"person": person(0, recommendation_id="d1",
                                               photos=[fake.base + "/p/d1a?sig=1", fake.base + "/p/d1b?sig=1"]),
                                               "question": {"key": "q", "text": "?"}})
    fake.routes[("GET", "/v1/searches/latest")] = (200, {
        "count": n, "sheet_url": fake.base + "/p/sheet?sig=1", "without": [],
        "people": [person(i, number=i, recommendation_id=f"r{i}", photo_url=fake.base + f"/p/r{i}?sig=1")
                   for i in range(1, n + 1)]})


def test_people_calls_both_at_once(connected, fake, monkeypatch):
    setup_people(fake)
    monkeypatch.setattr(backend, "TIMEOUT", 0.6)
    fake.delay["/v1/daily"] = 0.4
    fake.delay["/v1/searches/latest"] = 0.4
    t0 = time.monotonic()
    r = connected.get("/api/people", headers=OWNER)
    assert r.status_code == 200
    assert time.monotonic() - t0 < 0.75  # 차례로 부르면 0.8초가 넘는다


def test_state_carries_people_so_the_first_screen_needs_one_round_trip(connected, fake, monkeypatch):
    setup_people(fake)
    monkeypatch.setattr(backend, "TIMEOUT", 0.6)
    for path in ("/v1/me", "/v1/daily", "/v1/searches/latest"):
        fake.delay[path] = 0.3
    t0 = time.monotonic()
    j = connected.get("/api/state", headers=OWNER).get_json()
    assert time.monotonic() - t0 < 0.6  # 차례로 부르면 0.9초가 넘는다
    assert j["reachable"] is True
    alone = connected.get("/api/people", headers=OWNER).get_json()
    ids = lambda d: [d["daily"]["recommendation_id"]] + [c["recommendation_id"] for c in d["people"]]
    assert ids(j["people"]) == ids(alone) and len(ids(alone)) == 11  # 사진 key 는 부를 때마다 새로 만든다


def test_state_leaves_people_out_when_the_list_fails(connected, fake):
    fake.routes[("GET", "/v1/daily")] = (500, {"error": {"code": "server_error", "message": "x"}})
    j = connected.get("/api/state", headers=OWNER).get_json()
    assert j["reachable"] is True and "people" not in j  # 화면이 api/people 을 따로 불러 오류를 보여 준다


def test_get_survives_a_connection_the_server_closed(connected, fake, monkeypatch):
    # 가짜 서버(HTTP/1.0)는 응답마다 연결을 닫는다. 열어 둔 연결이 끊겨 있어도 요청은 실패하지 않는다
    monkeypatch.setattr(backend, "_kept", backend.threading.local())
    setup_people(fake)
    for _ in range(3):
        assert connected.get("/api/people", headers=OWNER).status_code == 200


def test_people_merges_order_and_reasons(connected, fake):
    setup_people(fake)
    items = [{"recommendation_id": "r3", "reasons": ["매주 산에 가요.", "<b>둘째</b>"]},
             {"recommendation_id": "r7", "reasons": []},
             {"recommendation_id": "d1", "reasons": ["오늘의 이유"]},
             {"recommendation_id": "gone", "reasons": ["없는 사람"]}]
    assert connected.post("/api/reasons", json={"items": items}).status_code == 200
    r = connected.get("/api/people", headers=OWNER)
    j = r.get_json()
    assert [p["number"] for p in j["people"]] == [3, 7, 1, 2, 4, 5, 6, 8, 9, 10]
    assert j["picked"] == 2
    assert j["people"][0]["reasons"] == ["매주 산에 가요.", "<b>둘째</b>"]
    assert j["people"][2]["reasons"] == []
    assert j["daily"]["nickname"] == "별명0" and j["daily"]["reasons"] == ["오늘의 이유"]
    text = r.get_data(as_text=True)
    assert "http" not in text and "sig=" not in text  # 사진 주소가 아니라 key 만 준다
    assert "소개글" not in text  # 목록에는 상대가 쓴 글을 싣지 않는다
    assert all(isinstance(p["photo"], str) and len(p["photo"]) < 20 for p in j["people"])


def test_people_without_search_or_daily(connected, fake):
    fake.routes[("GET", "/v1/daily")] = (200, {"person": None, "question": None})
    r = connected.get("/api/people", headers=OWNER)  # /searches/latest 는 404
    assert r.status_code == 200
    assert r.get_json() == {"daily": None, "people": [], "picked": 0}


def test_people_passes_api_error(connected, fake):
    fake.routes[("GET", "/v1/daily")] = (403, {"error": {"code": "paused", "message": "확인할 것이 있어 잠시 멈췄어요. 끝나면 이메일로 알려 드릴게요."}})
    r = connected.get("/api/people", headers=OWNER)
    assert r.status_code == 403 and code(r) == "paused"
    assert r.get_json()["error"]["message"].startswith("확인할 것이 있어")


def test_person_detail(connected, fake):
    fake.routes[("GET", "/v1/recommendations/r3")] = (200, person(3, recommendation_id="r3", my_like="pending", phone="010-LEAK",
                                                      photos=[fake.base + f"/p/x{i}?s=1" for i in range(3)]))
    connected.post("/api/reasons", json={"items": [{"recommendation_id": "r3", "reasons": ["이유"]}]})
    r = connected.get("/api/people/r3", headers=OWNER)
    j = r.get_json()
    assert j["nickname"] == "별명3" and j["intro"] == "소개글3" and j["my_like"] == "pending"
    assert j["answers"] == [{"question": "주말엔?", "answer": "산에 가요"}]
    assert len(j["photos"]) == 3 and j["reasons"] == ["이유"]
    assert "phone" not in j and "LEAK" not in r.get_data(as_text=True)


def test_bad_ids_never_reach_api(connected, fake):
    assert connected.get("/api/people/a.b", headers=OWNER).status_code == 404
    assert connected.get("/api/people/..%2Fme", headers=OWNER).status_code == 404
    assert connected.post("/api/inbox/a%3Fb/shown", headers=OWNER).status_code == 404
    assert connected.post("/api/likes", json={"recommendation_id": "../x"}, headers=OWNER).status_code == 400
    assert fake.calls == []


# ---------------------------------------------------------------- 이유

def test_reasons_limits(connected):
    def post(items):
        return connected.post("/api/reasons", json={"items": items}).status_code

    def item(i, lines=("a",)):
        return {"recommendation_id": f"r{i}", "reasons": list(lines)}

    assert post([item(i, ["가" * 100] * 3) for i in range(11)]) == 200
    assert post([item(i) for i in range(12)]) == 400
    assert post([item(1, ["a"] * 4)]) == 400
    assert post([item(1, ["가" * 101])]) == 400
    assert post([item(1), item(1)]) == 400
    assert post([{"recommendation_id": 3, "reasons": []}]) == 400
    assert post("x") == 400
    con = sqlite_db()
    assert con.execute("SELECT count(*) FROM reason").fetchone()[0] == 11  # 거절된 요청은 저장을 바꾸지 않는다
    con.close()


# ---------------------------------------------------------------- 사진과 응답 크기

def photo_key(connected, fake, raw, path="/p/big"):
    fake.routes[("GET", path)] = raw
    fake.routes[("GET", "/v1/me/profile")] = (200, {"version": 2, "published_version": 2, "age": 31, "gender": "female",
                                              "profile": {"nickname": "가을산책"}, "photos": [fake.base + path + "?t=abc"]})
    return connected.get("/api/me", headers=OWNER).get_json()["photos"][0]


def test_photo_is_small_base64_under_limit(connected, fake):
    raw = b"\xff\xd8" + bytes(range(256)) * 507  # 약 130KB
    assert 129_000 < len(raw) <= 130_000
    key = photo_key(connected, fake, raw)
    fake.calls.clear()
    r = connected.get("/api/photo/" + key, headers=OWNER)
    assert r.status_code == 200
    assert len(r.get_data()) < LIMIT
    j = r.get_json()
    assert j["type"] == "image/jpeg" and base64.b64decode(j["data"]) == raw
    assert fake.paths() == ["/p/big?t=abc&size=small"]
    assert r.headers["Cache-Control"] == "no-store"


def test_photo_too_big_is_refused(connected, fake):
    key = photo_key(connected, fake, b"x" * 150_000)
    r = connected.get("/api/photo/" + key, headers=OWNER)
    assert r.status_code == 502 and len(r.get_data()) < 1000


def test_photo_unknown_expired_or_closed(connected, fake):
    assert code(connected.get("/api/photo/nokey", headers=OWNER)) == "photo_gone"
    key = photo_key(connected, fake, b"abc")
    con = sqlite_db()
    con.execute("UPDATE photo SET expires_at = ?", (time.time() - 1,))
    con.commit()
    con.close()
    r = connected.get("/api/photo/" + key, headers=OWNER)
    assert r.status_code == 404 and code(r) == "photo_gone"
    key = photo_key(connected, fake, b"abc")
    del fake.routes[("GET", "/p/big")]  # 에소가 주소를 닫았다
    r = connected.get("/api/photo/" + key, headers=OWNER)
    assert r.status_code == 404 and code(r) == "photo_gone"


def test_photo_only_opens_eso_addresses(connected, fake):
    key = photo_key(connected, fake, b"abc")
    con = sqlite_db()
    for bad in ("http://127.0.0.1:1/p/x", fake.base + "/v1/me", "file:///etc/passwd", fake.base + "@evil.example/p/x"):
        con.execute("UPDATE photo SET url = ?", (bad,))
        con.commit()
        fake.calls.clear()
        assert connected.get("/api/photo/" + key, headers=OWNER).status_code == 404
        assert fake.calls == []
    con.close()


def big_person(i):
    return person(i, hobbies=["취미" * 10] * 20, written_by_member={
        "notice": "n", "intro": "가" * 500, "answers": [{"question": "질문" * 20, "answer": "답" * 300}] * 10})


def test_inbox_stays_under_limit(connected, fake):
    items = [{"id": f"i{i}", "kind": "like_received", "is_new": True, "created_at": "2026-12-18T10:00:00+09:00",
              "like_id": f"l{i}", "person": big_person(i), "photos": [fake.base + f"/p/a{i}?s=1"] * 3} for i in range(60)]
    matches = [{"nickname": f"연결{i}", "phone": "010-0000-0000", "matched_at": "2026-12-18T10:00:00+09:00",
                "person": big_person(i), "photos": [fake.base + f"/p/m{i}?s=1"] * 3} for i in range(60)]
    fake.routes[("GET", "/v1/inbox")] = (200, {"new_count": 60, "items": items})
    fake.routes[("GET", "/v1/matches")] = (200, {"items": matches})
    r = connected.get("/api/inbox", headers=OWNER)
    assert r.status_code == 200
    assert len(r.get_data()) < LIMIT
    j = r.get_json()
    assert j["more"] is True and 0 < len(j["likes"]) <= 20 and 0 < len(j["matches"]) <= 20


def test_every_response_is_capped(connected, fake):
    fake.routes[("GET", "/v1/recommendations/r1")] = (200, person(1, recommendation_id="r1", written_by_member={
        "notice": "n", "intro": "가" * 300_000, "answers": []}))
    r = connected.get("/api/people/r1", headers=OWNER)
    assert r.status_code == 500 and len(r.get_data()) < 1000


# ---------------------------------------------------------------- 알림함, 호감, 수락

def setup_inbox(fake):
    like = {"id": "i1", "kind": "like_received", "is_new": True, "created_at": "2026-12-18T10:00:00+09:00", "like_id": "l1",
            "person": person(5, phone="010-LEAK"), "photos": [fake.base + f"/p/r{i}?s=1" for i in range(3)], "phone": "010-LEAK"}
    m = {"nickname": "필름한롤", "phone": "010-0000-7715", "matched_at": "2026-12-17T10:00:00+09:00",
         "person": person(6), "photos": [fake.base + "/p/m1?s=1"]}
    fake.routes[("GET", "/v1/inbox")] = (200, {"new_count": 2, "items": [like, {"id": "i2", "kind": "matched", "is_new": True,
                                                                           "created_at": "x", "match": m}]})
    fake.routes[("GET", "/v1/matches")] = (200, {"items": [m]})
    return m


def test_inbox_has_no_contact_before_accept(connected, fake):
    setup_inbox(fake)
    r = connected.get("/api/inbox", headers=OWNER)
    j = r.get_json()
    assert j["new_count"] == 2 and j["new_ids"] == ["i1", "i2"]
    assert len(j["likes"]) == 1
    like = j["likes"][0]
    assert like["like_id"] == "l1" and like["nickname"] == "별명5" and like["intro"] == "소개글5" and len(like["photos"]) == 3
    assert "phone" not in like and "LEAK" not in r.get_data(as_text=True)
    assert j["matches"][0]["phone"] == "010-0000-7715" and j["matches"][0]["nickname"] == "필름한롤"
    assert "http" not in r.get_data(as_text=True)
    assert sorted(p for p in fake.paths()) == ["/v1/inbox", "/v1/matches"]

def test_match_shows_the_contact_the_member_chose(connected, fake):
    m = setup_inbox(fake)
    for contact, shown in (({"kind": "kakao", "value": "film.roll"}, "카카오톡 아이디 film.roll"),
                           ({"kind": "instagram", "value": "film.roll"}, "인스타그램 @film.roll"),
                           ({"kind": "phone", "value": "010-0000-7715"}, "010-0000-7715")):
        m["contact"], m["phone"] = contact, (contact["value"] if contact["kind"] == "phone" else None)
        row = connected.get("/api/inbox", headers=OWNER).get_json()["matches"][0]
        assert row["phone"] == shown and row["inbox_id"] == "i2", contact


def test_shown_is_forwarded(connected, fake):
    fake.routes[("POST", "/v1/inbox/i1/shown")] = (204, {})
    r = connected.post("/api/inbox/i1/shown", headers=OWNER)
    assert r.status_code == 200 and r.get_json() == {"shown": True}
    assert fake.calls[0][:2] == ("POST", "/v1/inbox/i1/shown")


def test_send_like_and_errors(connected, fake):
    seen = []
    fake.routes[("POST", "/v1/likes")] = lambda b: (seen.append(b), (200, {"like_id": "l9", "status": "pending", "already_sent": False}))[1]
    r = connected.post("/api/likes", json={"recommendation_id": "r3"}, headers=OWNER)
    assert r.get_json() == {"like_id": "l9", "status": "pending", "already_sent": False}
    assert seen == [{"recommendation_id": "r3"}]
    fake.routes[("POST", "/v1/likes")] = (409, {"error": {"code": "they_liked_you", "message": "이분이 먼저 호감을 보냈어요.", "like_id": "l1"}})
    r = connected.post("/api/likes", json={"recommendation_id": "r3"}, headers=OWNER)
    assert r.status_code == 409 and r.get_json()["error"] == {"code": "they_liked_you", "message": "이분이 먼저 호감을 보냈어요.", "like_id": "l1"}
    msg = "호감은 하루 3번까지 보낼 수 있어요. 내일 0시부터 다시 보낼 수 있어요."
    fake.routes[("POST", "/v1/likes")] = (429, {"error": {"code": "like_limit", "message": msg, "retry_at": "2026-12-19T00:00:00+09:00"}})
    r = connected.post("/api/likes", json={"recommendation_id": "r3"}, headers=OWNER)
    assert r.status_code == 429 and r.get_json()["error"]["message"] == msg
    assert connected.post("/api/likes", json={}, headers=OWNER).status_code == 400


def test_accept_path(connected, fake):
    m = setup_inbox(fake)
    seen = []
    fake.routes[("POST", "/v1/likes/l1/answer")] = lambda b: (seen.append(b), (200, {"status": "accepted", "match": m}))[1]
    r = connected.post("/api/likes/l1/answer", json={"answer": "accept"}, headers=OWNER)
    assert r.status_code == 200
    j = r.get_json()
    assert seen == [{"answer": "accept"}]
    assert j["status"] == "accepted" and j["match"]["phone"] == "010-0000-7715" and j["match"]["nickname"] == "필름한롤"
    assert len(j["match"]["photos"]) == 1 and "http" not in r.get_data(as_text=True)


def test_decline_and_bad_answer(connected, fake):
    fake.routes[("POST", "/v1/likes/l1/answer")] = (200, {"status": "declined"})
    r = connected.post("/api/likes/l1/answer", json={"answer": "decline"}, headers=OWNER)
    assert r.get_json() == {"status": "declined"}
    assert connected.post("/api/likes/l1/answer", json={"answer": "maybe"}, headers=OWNER).status_code == 400
    fake.routes[("POST", "/v1/likes/l1/answer")] = (409, {"error": {"code": "like_closed", "message": "이미 끝난 호감이에요."}})
    r = connected.post("/api/likes/l1/answer", json={"answer": "accept"}, headers=OWNER)
    assert r.status_code == 409 and code(r) == "like_closed"


def test_accept_can_be_switched_off(connected, fake, monkeypatch):
    monkeypatch.setenv("ESO_APP_ACCEPT", "off")
    fake.routes[("POST", "/v1/likes/l1/answer")] = (200, {"status": "declined"})
    r = connected.post("/api/likes/l1/answer", json={"answer": "accept"}, headers=OWNER)
    assert r.status_code == 403 and code(r) == "human_required"
    assert r.get_json()["error"]["message"] == "수락은 에소 화면에서 직접 눌러 주세요."
    assert fake.calls == []
    assert connected.post("/api/likes/l1/answer", json={"answer": "decline"}, headers=OWNER).status_code == 200


# ---------------------------------------------------------------- 내 프로필

def test_me_profile(connected, fake):
    fake.routes[("GET", "/v1/me/profile")] = (200, {
        "version": 4, "published_version": 3, "age": 31, "gender": "female",
        "profile": {"nickname": "가을산책", "want": {"gender": "male", "age_min": 30, "age_max": 36}, "region_sido": "서울",
                    "region_detail": "마포구", "height_cm": 164, "hobbies": ["등산"], "intro": "쉬는 날엔 산에 올라요."},
        "photos": [fake.base + f"/p/w{i}?s=1" for i in range(3)]})
    j = connected.get("/api/me", headers=OWNER).get_json()
    assert j["nickname"] == "가을산책" and j["region"] == "서울 마포구" and j["unpublished"] is True and j["published"] is True
    assert j["want"] == {"gender": "male", "age_min": 30, "age_max": 36} and len(j["photos"]) == 3
    fake.routes[("GET", "/v1/me/profile")][1]["published_version"] = 4
    assert connected.get("/api/me", headers=OWNER).get_json()["unpublished"] is False


def test_tokens_never_appear_in_any_response(connected, fake):
    setup_people(fake)
    setup_inbox(fake)
    tok = stored_token()
    for path in ("/api/load", "/api/state", "/api/people", "/api/inbox", "/api/me", "/api/people/r1"):
        text = connected.get(path, headers=OWNER).get_data(as_text=True)
        assert tok[0] not in text and tok[1] not in text and "SECRET" not in text


def test_dev_role_env(client, monkeypatch):
    monkeypatch.setenv("ESO_DEV_ROLE", "owner")
    assert client.get("/api/state").get_json() == {"owner": True, "connected": False}
    assert client.get("/api/state", headers=MEMBER).status_code == 403


# ---------------------------------------------------------------- 리뷰에서 확인된 결함

def test_state_answers_before_the_screen_gives_up(connected, fake, monkeypatch):
    """PKL-2. 화면은 api/state 를 2.5초에 끊는다. 에소가 느려도 그 안에 reachable: false 로 답해야 한다."""
    assert backend.STATE_BUDGET < 2.5 - 0.3                   # index.html 의 RETRY_MS 보다 넉넉히 짧다
    monkeypatch.setattr(backend, "STATE_BUDGET", 0.4)          # TIMEOUT(3초)은 그대로 둔다
    fake.delay["/v1/me"] = 1.2
    t0 = time.monotonic()
    r = connected.get("/api/state", headers=OWNER)
    assert time.monotonic() - t0 < 0.9
    assert r.get_json() == {"owner": True, "connected": True, "reachable": False}
    # 토큰을 갱신한 뒤 /me 를 부르는 경우도 합쳐서 같은 시간 안에 답한다
    expire_token()
    fake.refresh_delay, fake.delay["/v1/me"] = 0.25, 0.25
    t0 = time.monotonic()
    r = connected.get("/api/state", headers=OWNER)
    assert time.monotonic() - t0 < 0.9
    assert r.get_json() == {"owner": True, "connected": True, "reachable": False}
    assert stored_token() is not None


def test_inbox_new_ids_are_only_what_the_screen_draws(connected, fake):
    """PKL-3. 화면이 그리지 않는 소식은 new_ids 에 넣지 않는다(화면은 new_ids 를 모두 알렸다고 표시한다)."""
    likes = [{"id": f"i{n}", "kind": "like_received", "is_new": True, "created_at": "x", "like_id": f"l{n}",
              "person": person(n), "photos": []} for n in range(25)]
    drawn = {"nickname": "필름한롤", "phone": "010-0000-7715", "matched_at": "2026-12-17T10:00:00+09:00", "person": person(6), "photos": []}
    old = [{"nickname": f"옛연결{n}", "phone": f"010-1111-00{n:02d}", "matched_at": "2026-12-01T10:00:00+09:00", "person": person(7),
            "photos": []} for n in range(19)]
    cut = {"nickname": "스물한번째", "phone": "010-2222-0000", "matched_at": "2026-11-01T10:00:00+09:00", "person": person(8), "photos": []}
    fake.routes[("GET", "/v1/inbox")] = (200, {"new_count": 27, "items": likes + [
        {"id": "m-drawn", "kind": "matched", "is_new": True, "created_at": "x", "match": drawn},
        {"id": "m-cut", "kind": "matched", "is_new": True, "created_at": "x", "match": cut}]})
    fake.routes[("GET", "/v1/matches")] = (200, {"items": [drawn] + old + [cut]})   # 화면에는 20명까지만 나간다
    j = connected.get("/api/inbox", headers=OWNER).get_json()
    assert [x["id"] for x in j["likes"]] == [f"i{n}" for n in range(20)]
    assert len(j["matches"]) == 20 and all(m["nickname"] != "스물한번째" for m in j["matches"])
    assert j["new_ids"] == [f"i{n}" for n in range(20)] + ["m-drawn"]
    assert j["matches"][0]["inbox_id"] == "m-drawn" and "inbox_id" not in j["matches"][1]
    assert j["new_count"] == 27                                # 뱃지의 수는 그대로다
