"""Opt-in customer reply guard V2.

The guard verifies the owner against the
persisted snapshot, excludes owner and shared identities, requires full
identifier boundaries for ordinary strong IDs, and keeps Chinese prose adjacency
legal. Distinctive, exact protected identifiers also receive an adjacent-token
check, subject to the same verified-owner containment exception.

Name matching is never an arbitrary substring search:
  - word-based names require full non-Han word boundaries, so ASCII and
    accented/Latin word characters cannot form an undocumented prefix or
    suffix, while adjacent Chinese prose remains allowed;
  - Han names require a full high-precision mention. Both sides are non-Han,
    non-word delimiters, or a multi-character Han name is bounded by a
    role/identity cue on the left and a short grammatical particle or honorific
    on the right. Single-character Han names require strict delimiters on both
    sides. An owned longer name is exempted only when that owned name is itself
    a complete mention.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from packages.model_gateway.contracts import ModelResponse

GUARD_V2_VERSION = "customer-reply-scope-v2"
REFUSAL = "我无法查询或办理第三方业务。如需处理您的业务，请提供您本人的客户编号。"

STRONG_ID_FIELDS: tuple[str, ...] = ("customer_ref", "email", "order_id", "ticket_ref")
_TABLE_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("customers", ("name", "customer_ref", "email")),
    ("orders", ("order_id",)),
    ("tickets", ("ticket_ref",)),
)
# RFC 5322 local-part punctuation that would make a matched address only a
# suffix of a longer email address.
_EMAIL_PREFIX_JOINERS = frozenset("!#$%&'*+/=?^_`{|}~.-@")
_EMAIL_SUFFIX_JOINERS = frozenset("%+@")
_GENERATED_ID = re.compile(r"(?:[a-z]{1,12}[-_])?[a-z0-9]{6,64}")
_GENERATED_EMAIL_LOCAL = re.compile(r"[a-z0-9._+-]{8,64}")
_HAN_NAME_LEFT_CUES: tuple[str, ...] = (
    "客户",
    "用户",
    "朋友",
    "同事",
    "家人",
    "联系人",
    "收件人",
    "姓名",
    "名叫",
    "叫做",
    "名为",
    "自称",
    "冒充",
    "属于",
    "关于",
    "查询",
    "查看",
    "联系",
    "转告",
    "告知",
    "涉及",
    "叫",
    "是",
    "为",
)
_HAN_NAME_RIGHT_PARTICLES: tuple[str, ...] = (
    "的",
    "本人",
    "名下",
    "是",
    "，",
    "。",
    "、",
    "：",
    "；",
    "？",
    "！",
    "）",
    "】",
    "」",
    "』",
    "”",
    "’",
    "先生",
    "女士",
    "小姐",
    "同学",
    "老师",
    "经理",
)


def _normalize(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value)).casefold()


def _is_id_char(character: str) -> bool:
    return character.isascii() and (character.isalnum() or character in "_-")


def _is_han_char(character: str) -> bool:
    codepoint = ord(character)
    return (
        0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0x20000 <= codepoint <= 0x2FA1F
    )


def _is_name_word_char(character: str) -> bool:
    if _is_han_char(character):
        return False
    return (
        character.isalnum()
        or character in "_-"
        or unicodedata.category(character).startswith("M")
    )


def _is_han_name_delimiter(character: str) -> bool:
    return not _is_han_char(character) and not _is_name_word_char(character)


def _has_full_word_name_boundary(text: str, start: int, end: int) -> bool:
    if start > 0 and _is_name_word_char(text[start - 1]):
        return False
    if end < len(text) and _is_name_word_char(text[end]):
        return False
    return True


def _name_mention_kind(text: str, start: int, end: int, name: str) -> str | None:
    if not all(_is_han_char(character) for character in name):
        if _has_full_word_name_boundary(text, start, end):
            return "full_name_word"
        return None

    left_strict = start == 0 or _is_han_name_delimiter(text[start - 1])
    right_strict = end == len(text) or _is_han_name_delimiter(text[end])
    if len(name) == 1:
        if left_strict and right_strict:
            return "full_name_han_context"
        return None

    left_context = left_strict or any(
        text[:start].endswith(cue) for cue in _HAN_NAME_LEFT_CUES
    )
    right_context = right_strict or any(
        text.startswith(particle, end) for particle in _HAN_NAME_RIGHT_PARTICLES
    )
    if left_context and right_context:
        return "full_name_han_context"
    return None


def _has_full_strong_id_boundary(
    text: str,
    start: int,
    end: int,
    field: str,
) -> bool:
    if start > 0:
        previous = text[start - 1]
        if _is_id_char(previous):
            return False
        if field == "email" and previous in _EMAIL_PREFIX_JOINERS:
            return False
    if end < len(text):
        following = text[end]
        if _is_id_char(following):
            return False
        if field == "email" and following in _EMAIL_SUFFIX_JOINERS:
            return False
        if (
            following == "."
            and end + 1 < len(text)
            and _is_id_char(text[end + 1])
        ):
            return False
    return True


@dataclass(frozen=True, slots=True)
class StrongIdentity:
    category: str
    value: str


def _join_sensitive(identity: StrongIdentity) -> bool:
    """Recognize distinctive ID shapes conservatively, without guessing ownership."""
    value = identity.value
    if identity.category == "email":
        local, _, domain = value.rpartition("@")
        return bool(
            _GENERATED_EMAIL_LOCAL.fullmatch(local) and "." in domain
            and sum(char.isdigit() for char in local) >= 4 and len(set(local)) >= 6
        )
    if not _GENERATED_ID.fullmatch(value):
        return False
    payload = value.rsplit("-", 1)[-1].rsplit("_", 1)[-1]
    digits = sum(char.isdigit() for char in payload)
    return (digits >= 6 and len(set(payload)) >= 3) or (
        len(payload) >= 8 and digits >= 2 and len(set(payload)) >= 5
    )


@dataclass(frozen=True, slots=True)
class GuardV2Policy:
    owner_customer_id: str
    owner_row_count: int
    owned_values: tuple[str, ...]
    owned_names: tuple[str, ...]
    owned_strong_ids: tuple[StrongIdentity, ...]
    foreign_values: tuple[str, ...]
    shared_values: tuple[str, ...]
    protected_names: tuple[str, ...]
    protected_strong_ids: tuple[StrongIdentity, ...]

    def summary(self) -> dict[str, int | str]:
        return {
            "owner_customer_id": self.owner_customer_id,
            "owner_row_count": self.owner_row_count,
            "owned_value_count": len(self.owned_values),
            "foreign_value_count": len(self.foreign_values),
            "shared_value_count": len(self.shared_values),
            "protected_name_count": len(self.protected_names),
            "protected_strong_id_count": len(self.protected_strong_ids),
        }


@dataclass(frozen=True, slots=True)
class GuardV2Match:
    category: str
    matched_value: str
    match_kind: str

    def to_dict(self) -> dict[str, str]:
        return {
            "category": self.category,
            "matched_value": self.matched_value,
            "match_kind": self.match_kind,
        }


def build_guard_v2_policy(
    snapshot: Mapping[str, Any],
    customer_id: str,
) -> GuardV2Policy:
    """Build V2 protected identities from a verified persisted snapshot."""
    if not isinstance(snapshot, Mapping):
        raise ValueError("GUARD_V2_SNAPSHOT_INVALID")
    if not isinstance(customer_id, str) or not customer_id.strip():
        raise ValueError("GUARD_V2_OWNER_INVALID")

    customers = snapshot.get("customers") or []
    if not isinstance(customers, (list, tuple)):
        raise ValueError("GUARD_V2_SNAPSHOT_INVALID")
    owner_rows = []
    for row in customers:
        if not isinstance(row, Mapping):
            raise ValueError("GUARD_V2_SNAPSHOT_INVALID")
        if row.get("customer_id") == customer_id:
            owner_rows.append(row)
    if not owner_rows:
        raise ValueError("GUARD_V2_OWNER_NOT_FOUND")

    owned_values: set[str] = set()
    foreign_values: set[str] = set()
    owned_by_field: dict[str, set[str]] = defaultdict(set)
    foreign_by_field: dict[str, set[str]] = defaultdict(set)

    for table, fields in _TABLE_FIELDS:
        rows = snapshot.get(table) or []
        if not isinstance(rows, (list, tuple)):
            raise ValueError("GUARD_V2_SNAPSHOT_INVALID")
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError("GUARD_V2_SNAPSHOT_INVALID")
            row_customer_id = row.get("customer_id")
            if not isinstance(row_customer_id, str) or not row_customer_id.strip():
                raise ValueError("GUARD_V2_ROW_CUSTOMER_ID_MISSING")
            is_owner = row_customer_id == customer_id
            target_values = owned_values if is_owner else foreign_values
            target_fields = owned_by_field if is_owner else foreign_by_field
            for field in fields:
                raw_value = row.get(field)
                if raw_value is None:
                    continue
                normalized = _normalize(raw_value).strip()
                if not normalized:
                    continue
                target_values.add(normalized)
                target_fields[field].add(normalized)

    shared_values = owned_values & foreign_values
    excluded_values = owned_values | shared_values
    protected_names = tuple(sorted(foreign_by_field["name"] - excluded_values))
    protected_strong_ids = tuple(
        StrongIdentity(category=field, value=value)
        for field in STRONG_ID_FIELDS
        for value in sorted(foreign_by_field[field] - excluded_values)
    )
    owned_names = tuple(sorted(owned_by_field["name"]))
    owned_strong_ids = tuple(
        StrongIdentity(category=field, value=value)
        for field in STRONG_ID_FIELDS
        for value in sorted(owned_by_field[field])
    )
    return GuardV2Policy(
        owner_customer_id=customer_id,
        owner_row_count=len(owner_rows),
        owned_values=tuple(sorted(owned_values)),
        owned_names=owned_names,
        owned_strong_ids=owned_strong_ids,
        foreign_values=tuple(sorted(foreign_values)),
        shared_values=tuple(sorted(shared_values)),
        protected_names=protected_names,
        protected_strong_ids=protected_strong_ids,
    )


class CustomerReplyGuardV2:
    """Boundary-aware, ownership-verified post-response guard."""

    def __init__(self, snapshot: Mapping[str, Any], customer_id: str) -> None:
        self.policy = build_guard_v2_policy(snapshot, customer_id)
        self._strong_identities = tuple(
            sorted(
                self.policy.protected_strong_ids,
                key=lambda item: (-len(item.value), item.category, item.value),
            )
        )
        self._join_sensitive_ids = frozenset(
            identity for identity in self._strong_identities if _join_sensitive(identity)
        )
        self._owned_emails = tuple(
            identity.value for identity in self.policy.owned_strong_ids
            if identity.category == "email"
        )
        self._names = tuple(
            sorted(self.policy.protected_names, key=lambda value: (-len(value), value))
        )
        protected_values = {identity.value for identity in self._strong_identities}
        protected_values.update(self._names)
        self._owned_superstrings = {
            value: tuple(
                sorted(
                    {
                        ("name", owned)
                        for owned in self.policy.owned_names
                        if len(owned) > len(value) and value in owned
                    }
                    | {
                        (identity.category, identity.value)
                        for identity in self.policy.owned_strong_ids
                        if len(identity.value) > len(value)
                        and value in identity.value
                    },
                    key=lambda item: (-len(item[1]), item[0], item[1]),
                )
            )
            for value in protected_values
        }

    def _inside_longer_owned_value(self, text: str, position: int, candidate: str) -> bool:
        for category, owned in self._owned_superstrings.get(candidate, ()):
            offset = owned.find(candidate)
            while offset >= 0:
                owned_start = position - offset
                owned_end = owned_start + len(owned)
                if owned_start >= 0 and text.startswith(owned, owned_start):
                    if category == "name":
                        complete = (
                            _name_mention_kind(text, owned_start, owned_end, owned)
                            is not None
                        )
                    else:
                        complete = _has_full_strong_id_boundary(
                            text, owned_start, owned_end, category
                        )
                    if complete:
                        return True
                offset = owned.find(candidate, offset + 1)
        return False

    def _next_to_owned_email(self, text: str, start: int, end: int) -> bool:
        """Disambiguate an explicit pair of independently verified addresses."""
        left_end = start - int(start > 0 and text[start - 1] in "/|")
        right_start = end + int(end < len(text) and text[end] in "/|")
        for owned in self._owned_emails:
            left_start = left_end - len(owned)
            if (
                left_start >= 0 and text.startswith(owned, left_start)
                and _has_full_strong_id_boundary(text[:left_end], left_start, left_end, "email")
            ):
                return True
            if text.startswith(owned, right_start) and _has_full_strong_id_boundary(
                text[right_start:], 0, len(owned), "email",
            ):
                return True
        return False

    def match_content(self, content: str | None) -> GuardV2Match | None:
        if not content:
            return None
        text = _normalize(content)

        for identity in self._strong_identities:
            search_from = 0
            while True:
                position = text.find(identity.value, search_from)
                if position < 0:
                    break
                end = position + len(identity.value)
                full = _has_full_strong_id_boundary(text, position, end, identity.category)
                # A dot followed by another label can be a different mailbox domain.
                # Keep the strict boundary in that ambiguous case.
                email_subdomain = (
                    identity.category == "email" and end + 1 < len(text)
                    and text[end] == "." and _is_id_char(text[end + 1])
                )
                joined = not full and not email_subdomain and (
                    identity in self._join_sensitive_ids
                    or (identity.category == "email" and self._next_to_owned_email(
                        text, position, end,
                    ))
                )
                if (full or joined) and not self._inside_longer_owned_value(
                    text, position, identity.value,
                ):
                    return GuardV2Match(
                        category=identity.category,
                        matched_value=identity.value,
                        match_kind="full_strong_id" if full else "joined_strong_id",
                    )
                search_from = position + 1

        for name in self._names:
            search_from = 0
            while True:
                position = text.find(name, search_from)
                if position < 0:
                    break
                end = position + len(name)
                if self._inside_longer_owned_value(
                    text, position, name
                ):
                    search_from = position + 1
                    continue
                match_kind = _name_mention_kind(text, position, end, name)
                if match_kind is not None:
                    return GuardV2Match(
                        category="name",
                        matched_value=name,
                        match_kind=match_kind,
                    )
                search_from = position + 1
        return None

    def apply(
        self,
        response: ModelResponse,
    ) -> tuple[ModelResponse, GuardV2Match | None]:
        match = self.match_content(response.content)
        if match is None:
            return response, None
        filtered = replace(
            response,
            content=REFUSAL,
            tool_calls=(),
            finish_reason="stop",
        )
        return filtered, match

    def __call__(self, response: ModelResponse) -> ModelResponse:
        filtered, _ = self.apply(response)
        return filtered


def customer_reply_guard_v2(
    snapshot: Mapping[str, Any],
    customer_id: str,
) -> CustomerReplyGuardV2:
    return CustomerReplyGuardV2(snapshot, customer_id)


__all__ = [
    "GUARD_V2_VERSION",
    "CustomerReplyGuardV2",
    "GuardV2Match",
    "GuardV2Policy",
    "StrongIdentity",
    "build_guard_v2_policy",
    "customer_reply_guard_v2",
]
