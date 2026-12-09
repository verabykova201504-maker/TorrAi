"""R1-R4: integrity, signatures, quarantine verdicts."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Any

from ..core.components import component_digest, files_for_component
from ..core.models import Manifest, VerificationVerdict
from ..core.paths import safe_relative_path

try:
    from nacl.exceptions import BadSignatureError
    from nacl.signing import SigningKey, VerifyKey

    HAS_NACL = True
except ImportError:  # pragma: no cover
    HAS_NACL = False
    SigningKey = VerifyKey = None  # type: ignore
    BadSignatureError = Exception  # type: ignore


def canonical(manifest: Manifest) -> bytes:
    data = manifest.to_dict(with_signature=False)
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def hash_file(path: str | Path, chunk_size: int = 4 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


class Signer:
    """Ed25519 when PyNaCl is present, HMAC-SHA256 dev fallback otherwise."""

    def __init__(self, key_path: str | Path) -> None:
        self.key_path = Path(key_path)
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        if self.key_path.exists():
            raw = bytes.fromhex(self.key_path.read_text(encoding="utf-8").strip())
        else:
            raw = SigningKey.generate().encode() if HAS_NACL else os.urandom(32)
            self.key_path.write_text(raw.hex(), encoding="utf-8")
        if HAS_NACL:
            self._signing_key = SigningKey(raw)
            self.public_hex = bytes(self._signing_key.verify_key).hex()
        else:
            self._secret = raw
            self.public_hex = hashlib.sha256(raw).hexdigest()

    def sign(self, manifest: Manifest) -> str:
        payload = canonical(manifest)
        if HAS_NACL:
            return base64.b64encode(self._signing_key.sign(payload).signature).decode("ascii")
        return hmac.new(self._secret, payload, hashlib.sha256).hexdigest()

    def verify(self, manifest: Manifest, signature: str) -> bool:
        payload = canonical(manifest)
        try:
            if HAS_NACL:
                VerifyKey(bytes.fromhex(manifest.signer or self.public_hex)).verify(payload, base64.b64decode(signature))
            else:
                expected = hmac.new(self._secret, payload, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(expected, signature):
                    return False
            return True
        except (BadSignatureError, ValueError, TypeError):
            return False


def sign_manifest(manifest: Manifest, signer: Signer) -> Manifest:
    manifest.signer = signer.public_hex
    manifest.signature = signer.sign(manifest)
    return manifest


def verify_manifest(
    manifest: Manifest,
    pinned_public_keys: list[str],
    fallback_signer: Signer | None = None,
) -> VerificationVerdict:
    reasons: list[str] = []
    if not manifest.signature:
        return VerificationVerdict("Unverified", "", False, False, "", ["нет подписи"])
    origin = False
    if manifest.signer in pinned_public_keys and fallback_signer is not None:
        origin = fallback_signer.verify(manifest, manifest.signature)
        if not origin:
            reasons.append("подпись не совпадает с зашитым ключом")
    else:
        reasons.append("ключ подписавшего не в списке доверенных (R3)")
    if not HAS_NACL:
        reasons.append("Ed25519 недоступен: используется dev HMAC")
    return VerificationVerdict(
        label="Verified" if origin else "Unverified",
        signer=manifest.signer[:12],
        integrity=False,  # filled by verify_release
        origin=origin,
        provenance="Matches HF" if manifest.webseeds else "",
        reasons=reasons,
    )


def verify_release(root: str | Path, manifest: Manifest, verdict: VerificationVerdict) -> VerificationVerdict:
    root = Path(root)
    failed: list[str] = []
    checked = 0
    for info in manifest.files:
        try:
            target = safe_relative_path(root, info.path)
        except ValueError as exc:
            failed.append(f"R5: {exc}")
            continue
        if not target.exists():
            failed.append(f"нет файла {info.path}")
            continue
        if target.stat().st_size < info.size:
            failed.append(f"короткий файл {info.path}")
            continue
        # R1: подписанный манифест может нести SHA-256 готового файла. Без хеша
        # проверяем только размер — дальше куски проверяет swarm/verify_pieces.
        if info.sha256 and hash_file(target) != info.sha256.lower():
            failed.append(f"R1: SHA-256 файла {info.path} не совпал с манифестом")
        checked += 1
    for component in manifest.components:
        try:
            safe_relative_path(root, component.path)
        except ValueError as exc:
            failed.append(f"R5: компонент {component.name}: {exc}")
            continue
        component_files = files_for_component(manifest.files, component)
        if not component_files:
            failed.append(f"R1: компонент {component.name} не содержит файлов")
            continue
        if not component.sha256:
            failed.append(f"R1: у компонента {component.name} нет SHA-256 в манифесте")
        elif component_digest(component_files) != component.sha256.lower():
            failed.append(
                f"R1: SHA-256 компонента {component.name} не совпал с манифестом"
            )
    verdict.integrity = not failed and (bool(manifest.files) or manifest.total_size == 0)
    verdict.reasons.extend(failed)
    if not verdict.integrity:
        verdict.label = "Invalid"
    elif verdict.origin:
        verdict.label = "Verified"
    return verdict


def layer_integrity_map(root: str | Path, manifest: Manifest) -> dict[int, bool]:
    """MODEL-06: ``{слой: совпал}`` для слоёв с SHA-256 в манифесте.

    Диапазон слоя — непрерывные байты конкатенации файлов манифеста с
    ``piece_start * piece_size`` (как ``hash_layer_bytes`` в storage.cache).
    Слои без хеша или с недоступными байтами в карту не попадают.
    """
    files: list[tuple[Path, int, int]] = []
    cursor = 0
    for info in manifest.files:
        try:
            path = safe_relative_path(root, info.path)
        except ValueError:
            return {}
        files.append((path, max(0, info.size), cursor))
        cursor += max(0, info.size)
    piece_size = max(1, manifest.piece_size)
    results: dict[int, bool] = {}
    for layer in manifest.layers:
        expected = str(getattr(layer, "sha256", "") or "").lower()
        if not expected:
            continue
        start = int(layer.piece_start) * piece_size
        end = start + max(0, int(layer.size))
        digest = hashlib.sha256()
        complete = True
        for path, size, file_start in files:
            seg_start, seg_end = max(start, file_start), min(end, file_start + size)
            if seg_start >= seg_end:
                continue
            if not path.exists() or path.stat().st_size < seg_end - file_start:
                complete = False
                break
            with open(path, "rb") as fh:
                fh.seek(seg_start - file_start)
                left = seg_end - seg_start
                while left > 0:
                    block = fh.read(min(1024 * 1024, left))
                    if not block:
                        complete = False
                        break
                    digest.update(block)
                    left -= len(block)
            if not complete:
                break
        if complete:
            results[int(layer.index)] = digest.hexdigest() == expected
    return results


def manifest_fingerprint(manifest: Manifest) -> str:
    return hashlib.sha256(canonical(manifest)).hexdigest()


def verify_piece_map(
    root: str | Path,
    manifest: Manifest,
    indices: list[int] | range | None = None,
    *,
    chunk_size: int = 4 * 1024 * 1024,
) -> dict[int, bool]:
    """R1 (MODEL-05): ``{кусок: совпал}`` только для полностью наличных кусков.

    Неполные куски в карту не попадают — вызывающий код сам решает, считать
    ли их missing (статус partial/healing после перезапуска).
    """
    if not manifest.piece_hashes:
        return {}
    algorithm = "sha1" if manifest.piece_hash_alg == "sha1" else "sha256"
    try:
        hashlib.new(algorithm)
    except ValueError:
        return {}
    piece_size = max(1, manifest.piece_size)
    files: list[tuple[Path, int, int]] = []
    cursor = 0
    for info in manifest.files:
        try:
            path = safe_relative_path(root, info.path)
        except ValueError:
            return {}
        files.append((path, max(0, info.size), cursor))
        cursor += max(0, info.size)
    total = cursor
    targets = range(len(manifest.piece_hashes)) if indices is None else indices
    results: dict[int, bool] = {}
    for index in targets:
        index = int(index)
        if index < 0 or index >= len(manifest.piece_hashes):
            continue
        start, end = index * piece_size, min((index + 1) * piece_size, total)
        if start >= end:
            continue
        current = hashlib.new(algorithm)
        complete = True
        for path, size, file_start in files:
            segment_start, segment_end = max(start, file_start), min(end, file_start + size)
            if segment_start >= segment_end:
                continue
            if not path.exists() or path.stat().st_size < segment_end - file_start:
                complete = False  # кусок ещё не докачан
                break
            with open(path, "rb") as fh:
                fh.seek(segment_start - file_start)
                left = segment_end - segment_start
                while left > 0:
                    block = fh.read(min(chunk_size, left))
                    if not block:
                        complete = False
                        break
                    current.update(block)
                    left -= len(block)
            if not complete:
                break
        if not complete:
            continue
        expected = manifest.piece_hashes[index].lower()
        results[index] = current.hexdigest() == expected
    return results


def verify_pieces(
    root: str | Path,
    manifest: Manifest,
    indices: list[int] | range | None = None,
    *,
    chunk_size: int = 4 * 1024 * 1024,
) -> tuple[bool, list[str]]:
    """R1: сверить наличные куски с хешами из подписанного манифеста.

    Куски, для которых данные ещё не докачаны, пропускаются: это не
    повреждение, а нормальное состояние загрузки. Ошибкой считается только
    несовпадение хеша у куска, все байты которого уже есть на диске.
    """
    if not manifest.piece_hashes:
        return True, []
    algorithm = "sha1" if manifest.piece_hash_alg == "sha1" else "sha256"
    try:
        hashlib.new(algorithm)
    except ValueError:
        return False, [f"R1: неизвестный алгоритм хеша кусков {algorithm}"]
    for info in manifest.files:
        try:
            safe_relative_path(root, info.path)
        except ValueError as exc:
            return False, [f"R5: {exc}"]
    results = verify_piece_map(root, manifest, indices, chunk_size=chunk_size)
    targets = range(len(manifest.piece_hashes)) if indices is None else list(indices)
    failed: list[str] = []
    for index in targets:
        index = int(index)
        if index < 0 or index >= len(manifest.piece_hashes):
            failed.append(f"R1: нет хеша для куска {index}")
        elif index in results and not results[index]:
            failed.append(f"R1: кусок {index} не совпадает с подписанным хешем")
    return not failed, failed
