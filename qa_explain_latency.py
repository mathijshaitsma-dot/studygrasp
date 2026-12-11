import json
import sys
import time
import uuid

from fastapi.testclient import TestClient

import auth
import backend
import cache_store
import core


USER_ID = f"qa_{uuid.uuid4().hex}"
EMAIL = f"{USER_ID}@local.invalid"
OWNER_ID = "59e0f1380a0a4259a375b7fe8705b2b8"
FILE_HASH = "6fbc144b9413e8f284495e9f4c3534136e4c8f3f208098fe4a3e5dc00ab6d08f"


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    source = core.load_meta(OWNER_ID, FILE_HASH)
    if not source:
        raise RuntimeError("Testdocument ontbreekt")
    cache_store.put_json("users", USER_ID, {
        "id": USER_ID, "email": EMAIL, "plan": "ultra", "created_at": time.time(),
        "email_verified": True, "salt": "", "password_hash": "",
    })
    copied = dict(source)
    copied["owner_id"] = USER_ID
    core.save_meta(USER_ID, FILE_HASH, copied)
    token = auth._new_session(USER_ID)
    try:
        started = time.perf_counter()
        with TestClient(backend.app) as client:
            response = client.post("/explain", headers={"Authorization": f"Bearer {token}"}, json={
                "file_hash": FILE_HASH, "page_index": 40, "language": "Nederlands",
                "detail_level": "normal", "mode": "explain", "audience_level": "intermediate",
                "stream": False, "force_refresh": True,
            })
        data = response.json()
        print(json.dumps({
            "seconds": round(time.perf_counter() - started, 2),
            "status": response.status_code,
            "model": data.get("model"),
            "markdown": data.get("markdown"),
            "error": data.get("message"),
        }, ensure_ascii=False, indent=2))
    finally:
        core.delete_meta(USER_ID, FILE_HASH)
        cache_store.delete_json("users", USER_ID)
        cache_store.delete_json("sessions", auth._token_key(token))


if __name__ == "__main__":
    main()
