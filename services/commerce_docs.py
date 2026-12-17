"""Approved operator documents are local data, never committed to GitHub."""
from dataclasses import dataclass
import hashlib
import json
import os
from database import db

MAX_CHARS=3200
MAX_BYTES=16000


@dataclass(frozen=True)
class Documents:
    terms: str
    privacy: str
    digest: str


def digest_for(terms,privacy):
    return hashlib.sha256(json.dumps([terms,privacy],ensure_ascii=False,separators=(",",":")).encode()).hexdigest()


def read_document(name):
    path=db.DATA_DIR/name
    if path.is_symlink() or not path.is_file():
        raise ValueError("Документы не опубликованы.")
    with path.open("rb") as f:
        raw=f.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:
        raise ValueError("Документ слишком длинный.")
    text=raw.decode("utf-8-sig").strip()
    if not 80<=len(text)<=MAX_CHARS or any(x in text.lower() for x in ("[заполнить]","[уточнить]","[утвердить]","[указать]","черновик","[placeholder]")):
        raise ValueError("Документы не готовы или слишком длинные.")
    return text


def load():
    if os.getenv("NORDKEY_STARS_PUBLIC_DOCUMENTS_CONFIRMED","false").strip().lower() not in {"1","true","yes"}:
        return None
    try:
        terms=read_document("commerce_terms.txt")
        privacy=read_document("commerce_privacy.txt")
        return Documents(terms,privacy,digest_for(terms,privacy))
    except (OSError,ValueError,UnicodeError):
        return None
