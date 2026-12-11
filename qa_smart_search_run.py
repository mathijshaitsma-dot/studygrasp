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
FOLDER_ID = "qa-performance-folder"
SOURCES = [
    "6fbc144b9413e8f284495e9f4c3534136e4c8f3f208098fe4a3e5dc00ab6d08f",
    "5cfad1f89de06768fa60a1dccc16c59d7cca28373aa20c54ea2e84d40e2cb20d",
]
OWNER_ID = "59e0f1380a0a4259a375b7fe8705b2b8"

def setup():
    cache_store.put_json("users", USER_ID, {
        "id": USER_ID, "email": EMAIL, "plan": "ultra", "created_at": time.time(),
        "email_verified": True, "salt": "", "password_hash": "",
    })
    cache_store.put_json("folders", USER_ID, {"folders": [{
        "id": FOLDER_ID, "name": "Receptoren en glucosehomeostase", "created_at": time.time(),
    }]})
    for file_hash in SOURCES:
        source = core.load_meta(OWNER_ID, file_hash)
        if not source:
            raise RuntimeError(f"Bronmetadata ontbreekt: {file_hash[:12]}")
        copied = dict(source)
        copied.update({"owner_id": USER_ID, "folder_id": FOLDER_ID})
        core.save_meta(USER_ID, file_hash, copied)
    return auth._new_session(USER_ID)

def cleanup(token):
    for file_hash in SOURCES:
        core.delete_meta(USER_ID, file_hash)
    cache_store.delete_json("folders", USER_ID)
    cache_store.delete_json("users", USER_ID)
    cache_store.delete_json("sessions", auth._token_key(token))

def main():
    sys.stdout.reconfigure(encoding="utf-8")
    token = setup()
    headers = {"Authorization": f"Bearer {token}"}
    cases = [
        ("map_verband_final", {
            "query": "Leg het verband uit tussen ligand-receptorbinding, enzymkinetiek en glucosehomeostase. Maak duidelijk welke bijdrage elk college aan dit verband levert en voeg geen kennis toe die niet in de colleges staat.",
            "folder_id": FOLDER_ID, "language": "Nederlands",
        }),
    ]
    output = []
    try:
        with TestClient(backend.app) as client:
            for case_id, body in cases:
                started = time.perf_counter()
                response = client.post("/smart-search", headers=headers, json=body)
                elapsed = time.perf_counter() - started
                data = response.json()
                output.append({
                    "id": case_id, "question": body["query"], "seconds": round(elapsed, 2),
                    "status": response.status_code, "cached": data.get("cached"),
                    "title": data.get("title"), "markdown": data.get("markdown"),
                    "citations": data.get("citations", []),
                    "documents_scanned": data.get("documents_scanned"),
                    "pages_scanned": data.get("pages_scanned"), "error": data.get("message"),
                })
    finally:
        cleanup(token)
    print(json.dumps(output, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
