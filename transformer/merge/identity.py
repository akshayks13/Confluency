"""Group records by shared email, with name and phone as a fallback."""
from __future__ import annotations

import hashlib
import logging
import uuid
from collections import defaultdict

from transformer.models.canonical import RawExtraction
from transformer.normalizers.email import gmail_base_address, is_gmail_alias, normalize_email
from transformer.normalizers.name import normalize_name
from transformer.normalizers.phone import normalize_phone

logger = logging.getLogger(__name__)

_UUID5_NAMESPACE = uuid.NAMESPACE_DNS


def resolve_identity(extractions: list[RawExtraction]) -> dict[str, list[RawExtraction]]:
    """Use shared emails first. Phone matches cannot bridge distinct email groups."""
    emails = [_email_keys(record) for record in extractions]
    contacts = [_contact_keys(record) for record in extractions]
    parent = list(range(len(extractions)))

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    email_owner: dict[str, int] = {}
    for index, keys in enumerate(emails):
        for key in keys:
            owner = email_owner.setdefault(key, index)
            parent[root(index)] = root(owner)

    email_groups: dict[tuple[str, str], set[int]] = defaultdict(set)
    phone_owner: dict[tuple[str, str], int] = {}
    for index, keys in enumerate(contacts):
        for key in keys:
            if emails[index]:
                email_groups[key].add(root(index))
            else:
                owner = phone_owner.setdefault(key, index)
                parent[root(index)] = root(owner)

    # Attach an email-free group only if all of its matching contacts point
    # to one email group. This preserves separate candidates in ambiguous cases.
    matches: dict[int, set[int]] = defaultdict(set)
    for index, keys in enumerate(contacts):
        if not emails[index]:
            for key in keys:
                matches[root(index)].update(email_groups[key])
    for index, candidates in matches.items():
        if len(candidates) == 1:
            parent[index] = next(iter(candidates))

    members: dict[int, list[int]] = defaultdict(list)
    for index in range(len(extractions)):
        members[root(index)].append(index)

    groups = {}
    for indices in members.values():
        group_emails = {email for index in indices for email in emails[index]}
        group_contacts = {key for index in indices for key in contacts[index]}
        if group_emails:
            candidate_id = hashlib.sha256(min(group_emails).encode()).hexdigest()[:16]
        elif group_contacts:
            name, phone = min(group_contacts)
            candidate_id = _uuid5_id(f"{name}:{phone}")
        else:
            index = indices[0]
            record = extractions[index]
            name, _ = normalize_name(record.full_name)
            key = record.record_key or f"{record.extracted_at.isoformat()}:{index}"
            candidate_id = _uuid5_id(f"record:{record.source_id}:{key}:{name or ''}")

        groups.setdefault(candidate_id, []).extend(extractions[index] for index in indices)

    logger.info("identity | total_extractions=%d | unique_candidates=%d", len(extractions), len(groups))
    return groups


def _email_keys(record: RawExtraction) -> set[str]:
    keys = set()
    identity_emails = record.emails if record.identity_emails is None else record.identity_emails
    for raw in identity_emails:
        email, _ = normalize_email(raw)
        if email:
            keys.add(gmail_base_address(email) if is_gmail_alias(email) else email)
    return keys


def _contact_keys(record: RawExtraction) -> set[tuple[str, str]]:
    name, _ = normalize_name(record.full_name)
    if not name:
        return set()
    keys = set()
    for raw in record.phones:
        phone, _ = normalize_phone(raw)
        if phone:
            keys.add((name.casefold(), phone))
    return keys


def _uuid5_id(key: str) -> str:
    return uuid.uuid5(_UUID5_NAMESPACE, key).hex[:16]
