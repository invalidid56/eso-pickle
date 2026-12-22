"""개발용. 가짜 에소 API와 미니앱 백엔드를 함께 띄워 브라우저로 화면을 본다.

    uv run python tests/devserver.py          # http://127.0.0.1:5050
    uv run python tests/devserver.py member   # 공유받은 사람으로 보기

피클 밖에서는 X-User-Role 헤더가 오지 않으므로 ESO_DEV_ROLE 로 대신한다.
"""
import base64
import os
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(__file__))
from conftest import FakeEso, _handler, backend, person  # noqa: E402

JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////"
    "wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAAA//EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AN//Z")


def main():
    fake = FakeEso()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _handler(fake))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    fake.base = base = f"http://127.0.0.1:{srv.server_address[1]}"
    os.environ.update(ESO_API_ORIGIN=base, ESO_WEB_ORIGIN=base, DATA_DIR=tempfile.mkdtemp(prefix="eso-mini-"),
                      ESO_DEV_ROLE=sys.argv[1] if len(sys.argv) > 1 else "owner")

    def urls(name, n=3):
        for i in range(n):
            fake.routes[("GET", f"/p/{name}{i}")] = JPEG
        return [f"{base}/p/{name}{i}?t=1" for i in range(n)]

    r = fake.routes
    r[("GET", "/v1/me")] = (200, {"status": "active", "next_step": "none", "inbox_new": 1})
    r[("GET", "/v1/daily")] = (200, {"person": person(0, nickname="주말장보기", recommendation_id="d1", photos=urls("d")), "question": None})
    people = [person(i, number=i, recommendation_id=f"r{i}", photo_url=urls(f"c{i}", 1)[0]) for i in range(1, 11)]
    r[("GET", "/v1/searches/latest")] = (200, {"count": 10, "sheet_url": None, "people": people, "without": []})
    for p in people + [r[("GET", "/v1/daily")][1]["person"]]:
        r[("GET", "/v1/recommendations/" + p["recommendation_id"])] = (200, dict(p, photos=urls("x" + p["recommendation_id"])))
    liked = set()

    def like(body):
        liked.add(body["recommendation_id"])
        r[("GET", "/v1/recommendations/" + body["recommendation_id"])][1]["my_like"] = "pending"
        return 200, {"like_id": "l" + body["recommendation_id"], "status": "pending", "already_sent": False}

    r[("POST", "/v1/likes")] = like
    match = {"nickname": "필름한롤", "phone": "010-0000-7715", "matched_at": "2026-12-18T10:00:00+09:00",
             "person": person(33, nickname="필름한롤"), "photos": urls("m")}
    box = {"new_count": 1, "items": [{"id": "i1", "kind": "like_received", "is_new": True, "created_at": "2026-12-18T09:00:00+09:00",
                                      "like_id": "l1", "person": person(33, nickname="필름한롤"), "photos": urls("r")}]}
    matches = {"items": []}
    r[("GET", "/v1/inbox")] = (200, box)
    r[("GET", "/v1/matches")] = (200, matches)
    r[("POST", "/v1/inbox/i1/shown")] = lambda b: (box.update(new_count=0), (204, {}))[1]

    def answer(body):
        box["items"].clear()
        if body["answer"] == "accept":
            matches["items"].append(match)
            return 200, {"status": "accepted", "match": match}
        return 200, {"status": "declined"}

    r[("POST", "/v1/likes/l1/answer")] = answer
    r[("GET", "/v1/me/profile")] = (200, {"version": 3, "published_version": 2, "age": 31, "gender": "female", "photos": urls("w"),
                                    "profile": {"nickname": "가을산책", "region_sido": "서울", "region_detail": "마포구", "height_cm": 164,
                                                "want": {"gender": "male", "age_min": 30, "age_max": 36}, "hobbies": ["등산", "서점"],
                                                "intro": "쉬는 날엔 산에 오르거나 동네 서점에 가요."}})
    port = int(os.environ.get("PORT", "5050"))
    print(f"화면: http://127.0.0.1:{port}/   연결: curl -X POST http://127.0.0.1:{port}/api/connect -H 'Content-Type: application/json' -d '{{\"code\": \"ac_good\"}}'")
    backend.app.run(host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
