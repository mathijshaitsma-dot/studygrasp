"""Installeer de Piper-stemmen van de docentmodus in cache/lesson-voices.

Standaard alleen de standaardstem per taal (dat is wat de Docker-image nodig heeft);
met `--all` ook de alternatieve stemmen uit `lesson_voice.CATALOG`, zodat je in de
app kunt kiezen welke stem je het prettigst vindt. Elk bestand wordt op grootte en
md5 gecontroleerd, dus een half gelukte download wordt de volgende keer overgedaan en
een geslaagde installatie kost niets.
"""
import hashlib
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lesson_voice import ALL_VOICES, CORE_VOICES, REVISION, VOICE_DIR  # noqa: E402

ROOT = f"https://huggingface.co/rhasspy/piper-voices/resolve/{REVISION}/"


def install(entry):
    for remote, meta in entry["files"].items():
        name = Path(remote).name
        dest = VOICE_DIR / (entry["key"] + ".MODEL_CARD" if name == "MODEL_CARD" else name)
        if dest.exists() and dest.stat().st_size == meta["size_bytes"]:
            with dest.open("rb") as f:
                if hashlib.file_digest(f, "md5").hexdigest() == meta["md5_digest"]:
                    continue
        with tempfile.NamedTemporaryFile(dir=VOICE_DIR, delete=False) as f:
            tmp = Path(f.name)
        try:
            with urlopen(ROOT + remote, timeout=90) as response, tmp.open("wb") as out:
                digest = hashlib.md5()
                while chunk := response.read(1024 * 1024):
                    out.write(chunk)
                    digest.update(chunk)
            if digest.hexdigest() != meta["md5_digest"] or tmp.stat().st_size != meta["size_bytes"]:
                raise ValueError(f"Incomplete voice download: {name}")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)
    print("Verified", entry["key"], flush=True)


if __name__ == "__main__":
    wanted = ALL_VOICES if "--all" in sys.argv else CORE_VOICES
    VOICE_DIR.mkdir(parents=True, exist_ok=True)
    with urlopen(ROOT + "voices.json", timeout=30) as resp:
        catalog = json.load(resp)
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(install, (catalog[key] for key in wanted)))
    print(f"{len(wanted)} stemmen staan klaar in {VOICE_DIR}")
