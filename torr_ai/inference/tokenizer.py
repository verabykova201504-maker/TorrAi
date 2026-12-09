"""Токенизатор из GGUF-метаданных (DIST-01): vocab, merges, special tokens.

Поддерживаются два семейства форматов, которые пишет llama.cpp конвертер:

- **Byte-level BPE** (``tokenizer.ggml.model`` = ``gpt2``/``llama`` с merges,
  Llama-3 и современные конверсии): претокенизация regex в духе llama.cpp,
  байтовое отображение GPT-2, слияние пар по рангам из ``tokenizer.ggml.merges``.
- **SentencePiece без merges** (старые Llama-2 GGUF с ``scores``): замена
  пробела на ``▁`` и жадный longest-match по словарю, байтовые токены
  ``<0xXX>`` — fallback для неизвестных символов.

Decode для BPE обратен encode (байты → UTF-8); для SPM ``▁`` → пробел.
Special-токены (``<s>``, ``</s>``, ``<|...|>``, присутствующие в словаре)
при encode распознаются как целые сегменты текста, при decode по умолчанию
пропускаются (``skip_special=True``).
"""
from __future__ import annotations

import re
import struct
from pathlib import Path

from .gguf import GgufFile

# Претокенизация в духе llama.cpp (gpt2/llama3). \p{L}/\p{N} из оригинала
# аппроксимированы ASCII-классами: не-ASCII буквы уйдут в ветку пунктуации,
# но байтовый BPE ниже всё равно покроет их посимвольно.
_TOKEN_RE = re.compile(
    r"(?i:'s|'t|'re|'ve|'m|'ll|'d)"
    r"|[^\r\nA-Za-z0-9]?[A-Za-z]+"
    r"|[0-9]{1,3}"
    r"| ?[^\sA-Za-z0-9]+[\r\n]*"
    r"|\s*[\r\n]+"
    r"|\s+(?!\S)"
    r"|\s+"
)


def _bytes_to_unicode() -> dict[int, str]:
    """Стандартное GPT-2 отображение байтов в печатные unicode-символы."""
    bs = list(range(ord("!"), ord("~") + 1)) + list(range(ord("¡"), ord("¬") + 1)) + list(range(ord("®"), ord("ÿ") + 1))
    cs = bs[:]
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return {b: chr(c) for b, c in zip(bs, cs)}


_BYTE_ENCODER = _bytes_to_unicode()
_BYTE_DECODER = {v: k for k, v in _BYTE_ENCODER.items()}
_SPECIAL_RE = re.compile(r"<[^<>]{1,64}>")


class GgufTokenizer:
    """Токенизатор, считанный из метаданных GGUF (DIST-01)."""

    def __init__(
        self,
        tokens: list[str],
        merges: list[str] | None = None,
        scores: list[float] | None = None,
        *,
        bos_id: int | None = None,
        eos_id: int | None = None,
        unk_id: int | None = None,
        model: str = "",
        add_bos: bool = False,
    ) -> None:
        if not tokens:
            raise ValueError("пустой словарь токенизатора GGUF")
        self.tokens = list(tokens)
        self.merges = list(merges or [])
        self.scores = list(scores or [])
        self.model = str(model or "")
        self.bos_id = bos_id
        self.eos_id = eos_id
        self.unk_id = unk_id
        self.add_bos = bool(add_bos)
        self._token_to_id = {token: idx for idx, token in enumerate(self.tokens)}
        self._merge_ranks: dict[tuple[str, str], int] = {}
        for rank, merge in enumerate(self.merges):
            parts = str(merge).split(" ", 1)
            if len(parts) == 2:
                self._merge_ranks[(parts[0], parts[1])] = rank
        self._specials = {
            token: idx
            for token, idx in self._token_to_id.items()
            if _SPECIAL_RE.fullmatch(token)
        }

    # ---------- загрузка из GGUF ----------

    @classmethod
    def from_gguf(cls, path: str | Path) -> "GgufTokenizer":
        """Считать токенизатор из заголовка GGUF (веса не загружаются)."""
        meta = GgufFile(path).metadata
        tokens = [str(token) for token in (meta.get("tokenizer.ggml.tokens") or [])]
        if not tokens:
            raise ValueError(f"в GGUF нет словаря токенизатора: {path}")
        merges = [str(m) for m in (meta.get("tokenizer.ggml.merges") or [])]
        scores = [float(s) for s in (meta.get("tokenizer.ggml.scores") or [])]
        return cls(
            tokens,
            merges=merges,
            scores=scores,
            bos_id=_as_int(meta.get("tokenizer.ggml.bos_token_id")),
            eos_id=_as_int(meta.get("tokenizer.ggml.eos_token_id")),
            unk_id=_as_int(meta.get("tokenizer.ggml.unknown_token_id")),
            model=str(meta.get("tokenizer.ggml.model") or ""),
            add_bos=bool(meta.get("tokenizer.ggml.add_bos_token") or False),
        )

    @property
    def vocab_size(self) -> int:
        return len(self.tokens)

    def __len__(self) -> int:
        return len(self.tokens)

    # ---------- encode ----------

    def encode(self, text: str, add_bos: bool | None = None) -> list[int]:
        """Текст → id токенов (special-сегменты распознаются целиком)."""
        ids: list[int] = []
        use_bos = self.add_bos if add_bos is None else bool(add_bos)
        if use_bos and self.bos_id is not None:
            ids.append(int(self.bos_id))
        pos = 0
        for match in _SPECIAL_RE.finditer(text or ""):
            token_id = self._specials.get(match.group())
            if token_id is None:
                continue
            ids.extend(self._encode_plain(text[pos : match.start()]))
            ids.append(token_id)
            pos = match.end()
        ids.extend(self._encode_plain((text or "")[pos:]))
        return ids

    def _encode_plain(self, text: str) -> list[int]:
        if not text:
            return []
        if self._merge_ranks:
            return self._encode_bpe(text)
        return self._encode_sentencepiece(text)

    def _encode_bpe(self, text: str) -> list[int]:
        ids: list[int] = []
        for chunk in _TOKEN_RE.findall(text):
            byte_chars = [_BYTE_ENCODER[b] for b in chunk.encode("utf-8")]
            merged = self._apply_merges(byte_chars)
            for token in merged:
                token_id = self._token_to_id.get(token)
                if token_id is None:
                    if self.unk_id is None:
                        raise ValueError(f"токен {token!r} отсутствует в словаре GGUF")
                    token_id = int(self.unk_id)
                ids.append(token_id)
        return ids

    def _apply_merges(self, symbols: list[str]) -> list[str]:
        symbols = list(symbols)
        while len(symbols) >= 2:
            pair = min(
                (
                    (self._merge_ranks.get((a, b), None), i)
                    for i, (a, b) in enumerate(zip(symbols, symbols[1:]))
                ),
                key=lambda item: (item[0] is None, item[0], item[1]),
                default=(None, 0),
            )
            if pair[0] is None:
                break
            idx = pair[1]
            symbols = symbols[:idx] + [symbols[idx] + symbols[idx + 1]] + symbols[idx + 2 :]
        return symbols

    def _encode_sentencepiece(self, text: str) -> list[int]:
        normalized = "▁" + text.replace(" ", "▁") if text else text
        ids: list[int] = []
        pos = 0
        max_len = max((len(t) for t in self.tokens), default=1)
        while pos < len(normalized):
            found: tuple[int, int] | None = None
            for end in range(min(len(normalized), pos + max_len), pos, -1):
                candidate = normalized[pos:end]
                token_id = self._token_to_id.get(candidate)
                if token_id is not None:
                    found = (token_id, end - pos)
                    break
            if found is not None:
                ids.append(found[0])
                pos += found[1]
                continue
            byte_token = f"<0x{ord(normalized[pos]):02X}>"
            byte_id = self._token_to_id.get(byte_token)
            if byte_id is not None:
                ids.append(byte_id)
            elif self.unk_id is not None:
                ids.append(int(self.unk_id))
            else:
                raise ValueError(f"символ {normalized[pos]!r} отсутствует в словаре GGUF")
            pos += 1
        return ids

    # ---------- decode ----------

    def decode(self, ids: list[int], skip_special: bool = True) -> str:
        """Id токенов → текст."""
        if self._merge_ranks:
            byte_values: list[int] = []
            parts: list[str] = []

            def flush() -> None:
                if byte_values:
                    parts.append(bytes(byte_values).decode("utf-8", "replace"))
                    byte_values.clear()

            for token_id in ids:
                if not (0 <= int(token_id) < len(self.tokens)):
                    continue
                token = self.tokens[int(token_id)]
                if token in self._specials:
                    flush()
                    if not skip_special:
                        parts.append(token)
                    continue
                for char in token:
                    value = _BYTE_DECODER.get(char)
                    if value is not None:
                        byte_values.append(value)
            flush()
            return "".join(parts)
        parts = []
        buffer = bytearray()
        for token_id in ids:
            if not (0 <= int(token_id) < len(self.tokens)):
                continue
            token = self.tokens[int(token_id)]
            if token in self._specials:
                if buffer:
                    parts.append(bytes(buffer).decode("utf-8", "replace"))
                    buffer.clear()
                if not skip_special:
                    parts.append(token)
                continue
            if token.startswith("<0x") and token.endswith(">"):
                try:
                    buffer.append(int(token[3:-1], 16))
                    continue
                except ValueError:
                    pass
            if buffer:
                parts.append(bytes(buffer).decode("utf-8", "replace"))
                buffer.clear()
            parts.append(token.replace("▁", " "))
        if buffer:
            parts.append(bytes(buffer).decode("utf-8", "replace"))
        return "".join(parts).lstrip(" ")


def _as_int(value: object) -> int | None:
    try:
        return int(value) if value is not None else None  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def tokenizer_for_model(path: str | Path) -> GgufTokenizer | None:
    """Токенизатор GGUF или ``None``, если файла/словаря нет (DIST-01)."""
    try:
        return GgufTokenizer.from_gguf(path)
    except Exception:
        return None


__all__ = ["GgufTokenizer", "tokenizer_for_model"]
