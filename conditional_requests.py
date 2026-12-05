#!/usr/bin/env python3
"""RFC 9110 ``If-None-Match`` evaluation for Kindid.

One implementation shared by the dynamic SPA shell response and the plain
static-file response, so both answer conditional GET/HEAD requests the same way.

``If-None-Match`` uses **weak comparison** (RFC 9110 section 13.1.2): the ``W/``
prefix is ignored on both sides. That matters in production, where Cloudflare
forwards our strong entity tag as ``W/"..."``; a client then echoes a weak
validator that still describes the same bytes.

A ``*`` wildcard matches whenever a current representation exists. Both callers
invoke this only after a representation has been resolved, so ``*`` is satisfied
by reaching this function, not by inspecting the header alone.
"""

WILDCARD = "*"


def strip_weak(value):
    """Return an entity-tag without its optional ``W/`` weakness prefix."""
    text = (value or "").strip()
    if text[:2].lower() == "w/":
        text = text[2:].strip()
    return text


def parse_if_none_match(header_value):
    """Parse an ``If-None-Match`` header into ``["*"]`` or quoted entity-tags.

    Entity-tags are opaque quoted strings and may themselves contain commas, so
    the header cannot be split on commas. Unparseable fragments are skipped
    rather than treated as a match.
    """
    if not header_value or not isinstance(header_value, str):
        return []
    text = header_value.strip()
    if text == WILDCARD:
        return [WILDCARD]

    tags = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in " \t,":
            index += 1
            continue
        if text[index:index + 2].lower() == "w/":
            index += 2
            continue
        if char == '"':
            end = text.find('"', index + 1)
            if end == -1:
                break
            tags.append(text[index:end + 1])
            index = end + 1
            continue
        comma = text.find(",", index)
        if comma == -1:
            break
        index = comma + 1
    return tags


def not_modified(header_value, etag):
    """True when the request's validators match the current entity tag."""
    if not etag:
        return False
    tags = parse_if_none_match(header_value)
    if not tags:
        return False
    if WILDCARD in tags:
        return True
    target = strip_weak(etag)
    return any(strip_weak(tag) == target for tag in tags)
