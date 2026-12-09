import json
import math
import uuid
from datetime import UTC, datetime

from cryptography.fernet import Fernet, InvalidToken
from pymongo.collection import Collection

import config
from identity_check import ServiceMisconfigured


def _cipher() -> Fernet:
    if not config.VOICEPRINT_KEY:
        raise ServiceMisconfigured("VOICEPRINT_KEY is not set.")
    return Fernet(config.VOICEPRINT_KEY)


def encrypt_embedding(embedding: list[float]) -> bytes:
    return _cipher().encrypt(json.dumps(embedding).encode())


def decrypt_embedding(encrypted: bytes) -> list[float]:
    try:
        return json.loads(_cipher().decrypt(encrypted))
    except InvalidToken as exc:
        # Wrong or rotated key: a server problem, not the user's fault.
        raise ServiceMisconfigured("The voiceprint couldn't be decrypted.") from exc


def build_voiceprint(embeddings: list[list[float]]) -> list[float]:
    """Combine the embeddings of several recordings into one voiceprint:
    the average of each scaled to length 1, so no take counts more for
    being louder."""
    if not embeddings:
        raise ValueError("At least one recording is needed.")
    scaled = []
    for embedding in embeddings:
        length = math.sqrt(sum(x * x for x in embedding))
        if not length:
            raise ValueError("A recording had no voice in it.")
        scaled.append([x / length for x in embedding])
    return [sum(values) / len(scaled) for values in zip(*scaled, strict=True)]


def save_voiceprint(voiceprints: Collection, user_id: str, embedding: list[float]) -> None:
    """Store a user's voiceprint, encrypted, replacing any earlier one.
    Callers decide whether replacing is allowed (enrollment refuses to)."""
    encrypted = encrypt_embedding(embedding)
    voiceprints.replace_one(
        {"_id": user_id},
        {
            "_id": user_id,
            "voiceprint": encrypted,
            # A voiceprint only compares with embeddings from the same model.
            "model": config.EMBEDDING_MODEL,
            "created_at": datetime.now(UTC),
            # New on every save, so a voice check can tell that the
            # voiceprint it compared against was replaced meanwhile (#236).
            "version": uuid.uuid4().hex,
        },
        upsert=True,
    )


def has_voiceprint(voiceprints: Collection, user_id: str) -> bool:
    """Whether the user has a voiceprint from the current model. Needs no
    key, so it works even when voice checks are unavailable."""
    return voiceprints.count_documents({"_id": user_id, "model": config.EMBEDDING_MODEL}, limit=1) > 0


def load_voiceprint(voiceprints: Collection, user_id: str) -> list[float] | None:
    """Return the user's decrypted voiceprint, or None if they haven't
    enrolled (or enrolled with a different model, so must enroll again)."""
    return load_voiceprint_and_version(voiceprints, user_id)[0]


def load_voiceprint_and_version(voiceprints: Collection, user_id: str) -> tuple[list[float] | None, str | None]:
    """The voiceprint as load_voiceprint gives it, and the version it was
    read at (see voiceprint_version), from one read."""
    record = voiceprints.find_one({"_id": user_id})
    version = _version_of(record)
    if record is None or record.get("model") != config.EMBEDDING_MODEL:
        return None, version
    return decrypt_embedding(record["voiceprint"]), version


def voiceprint_version(voiceprints: Collection, user_id: str) -> str | None:
    """Changes whenever the voiceprint is saved. None if there's none, or it
    was saved before versions were kept (any save after that changes it)."""
    return _version_of(voiceprints.find_one({"_id": user_id}, {"version": 1}))


def _version_of(record: dict | None) -> str | None:
    return None if record is None else record.get("version")
