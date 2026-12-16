"""AI-checked non-negotiable requirements: a free-text filter judged by the model
against every known field of a listing and, only where the text doesn't settle it and
the watch allows it, its photos (colour, visible condition, damage, specs printed on the
box, ...) -- e.g. "must be green" or "engine
currently starts and runs, no rust" can be judged even when the description never
mentions it explicitly.

Text first, photos only when needed: the model first gets just the listing's data and
description and answers PASS, FAIL or UNKNOWN (the text doesn't say). Only on UNKNOWN are
photos looked at, a few per call, stopping at the first clear answer. Sending all photos
at once made the check fail both ways (live, gemma4:12b, a "Mac Mini M2 mit 8 GB RAM"
against "more than 32 GB of RAM"): with reasoning on it ran past the 120s timeout -- and a
timeout lets the listing through -- and with reasoning off the photos drowned out the
"8 GB" in the text and it answered PASS. Text-only got all of them right in ~5s.

Whether photos are looked at at all is each requirement's own "use photos" switch, not
the model's call. The model used to say itself whether a photo could settle a line, which
saved up to 10 photo calls (~16s each, live) per listing for things like "free
supercharging" -- but it also said no for the RAM of a Mac mini whose box, in the
photos, read "16GB unified memory" (live, gemma4:12b), and the listing passed "> 31 GB
RAM". With the switch off, a requirement the text doesn't settle gets the benefit of the
doubt.

Each requirement (one box in the watch form) is judged on its own, and the first FAIL
ends the check. Judged together, the model mixed them up: "must be green and have free
supercharging" against a listing saying only "green" came back "FAIL: no free
supercharging" (live, gemma4:12b, every time) -- a real match silently dropped.
"""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date
from typing import NamedTuple

import httpx

from ..adapters.base import Listing
from .client import AiUnavailable, OllamaClient

log = logging.getLogger("deal_finder.ai.dealbreakers")

# "several parts": a line can still hold more than one thing ("green and free
# supercharging"); without it the unmentioned part was a FAIL.
# "'>' means": a line starting with ">" read as quote formatting, so "> M1" became "must be
# an M1" (live: "FAIL: Chip is M6, not M1"; an M2 failed, an M1 passed). The requirement is
# also quoted in the user message. (Keep the example numbers unlike real requirements: with
# "'< 150000 km'" as the example, 160000 km passed "< 150000 km".)
# "newer than you know about": gemma4 failed an "Apple Mac mini M6" listing as "M6 chip is
# not a standard Apple silicon model (likely a typo for M2 or M4)". {today} is filled in
# per call (see _chat).
_RULES = (
    "You are screening ONE second-hand marketplace listing against ONE of a buyer's "
    "non-negotiable requirements. Answer FAIL when the listing clearly contradicts the "
    "requirement, or the requirement plainly cannot be met given the stated facts (e.g. "
    "requirement 'more than 32 GB of RAM' but the listing says 8 GB; requirement 'green' "
    "but the colour is red). If the requirement has several parts, judge each part on its "
    "own: a part the facts don't mention is never a FAIL, even when the other parts are "
    "mentioned or met. In a requirement, '>' means more than, or newer/later/better than, "
    "and '<' means less than, or older/earlier than (e.g. '> M1': a newer chip than the "
    "M1; '< 5 kg': lighter than 5 kg). Products and versions newer than you know about "
    "exist (today is {today}): never answer FAIL because you don't recognize a name or "
    "think it doesn't exist -- trust what the listing states. A requirement may say how to "
    "treat missing information; then follow it, where the data says 'no information'."
)

# "never a FAIL": without it the model answered "FAIL: Not stated if RAM is more than
# 32 GB" for a listing silent on RAM.
_TEXT_SYSTEM = _RULES + (
    " You only get the listing's text. Something the text doesn't mention is never a "
    "FAIL -- that's UNKNOWN. Respond with EXACTLY one line: 'FAIL: <short reason>' if "
    "the text clearly contradicts the requirement; 'PASS' if the text shows the "
    "requirement is met; 'UNKNOWN: <what the text doesn't say>' otherwise."
)

# Same "never a FAIL" rule: without it the photo step answered "FAIL: amount of RAM not
# specified" for photos that just didn't show the RAM.
_PHOTO_SYSTEM = _RULES + (
    " The listing's text didn't settle the requirement; you now also get some of its "
    "photos. Something neither the text nor these photos show is never a FAIL -- that's "
    "UNKNOWN. Respond with EXACTLY one line: 'FAIL: <short reason>' if the text or these "
    "photos clearly show the requirement is NOT met; 'PASS' if they show it IS met; "
    "'UNKNOWN' otherwise."
)

# Photos per model call (every photo is looked at, a batch at a time, until one settles it --
# damage/rust often only shows in the later close-ups): live, 3 still left the text facts intact; 5 at once made the
# model ignore a plainly stated "8 GB RAM" and answer PASS.
_PHOTOS_PER_CALL = 3

# Ollama's OpenAI-compatible endpoint rejects remote image_url values outright
# ("image URLs are not currently supported, please use base64 encoded data instead") --
# every image has to be fetched and inlined as a base64 data URI ourselves first.
_MAX_IMAGE_BYTES = 8 * 1024 * 1024  # skip anything unexpectedly huge rather than hang


def _image_data_uri(url: str) -> str | None:
    """Fetch one listing photo and return it as a base64 data: URI, or None if it
    can't be fetched/is too large -- a single broken image link must never abort the
    whole non-negotiables check."""
    try:
        resp = httpx.get(url, timeout=15.0, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError:
        return None
    if len(resp.content) > _MAX_IMAGE_BYTES:
        return None
    content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
    if not content_type.startswith("image/"):
        return None
    encoded = base64.b64encode(resp.content).decode("ascii")
    return f"data:{content_type};base64,{encoded}"


class UnreadableAnswer(AiUnavailable):
    """The model answered, but with no verdict in it: the server itself works."""


def _verdict(raw: str) -> tuple[str, str]:
    """("PASS" | "FAIL" | "UNKNOWN", detail) from the model's answer, tolerating markdown
    ("**FAIL**: ...") and a lead-in sentence. Raises AiUnavailable if there's no verdict
    in it at all (as UnreadableAnswer) -- an unreadable answer must not count as a PASS. A ">" is only dropped
    as a quote marker at the start of a line: "24GB RAM is not > 31 GB" keeps it."""
    text = re.sub(r"(?m)^\s*>\s?", "", re.sub(r"[*_`#]", "", raw or "")).strip()
    m = re.match(r"(PASS|FAIL|UNKNOWN)\b\s*:?\s*(.*)", text, re.IGNORECASE | re.DOTALL) or re.search(
        r"\b(FAIL|UNKNOWN|PASS)\b\s*:?\s*(.*)", text, re.IGNORECASE | re.DOTALL
    )
    if not m:
        raise UnreadableAnswer(f"no PASS/FAIL/UNKNOWN in the model's answer: {raw!r}")
    return m.group(1).upper(), m.group(2).strip().splitlines()[0].strip() if m.group(2).strip() else ""


def _photo_numbers(numbers: list[int]) -> str:
    """"photo 4", "photos 1–3" or, when one in between didn't download, "photos 1, 3"."""
    if len(numbers) == 1:
        return f"photo {numbers[0]}"
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        return f"photos {numbers[0]}–{numbers[-1]}"
    return "photos " + ", ".join(map(str, numbers))


def _chat(client: OllamaClient, system: str, content) -> str:
    # No reasoning: on a thinking model it's what pushed photo checks past the timeout,
    # and the text-only verdicts were just as right without it (and ~4x faster).
    today = date.today()
    system = system.replace("{today}", f"{today.day} {today:%B %Y}")
    return client.chat(
        [{"role": "system", "content": system}, {"role": "user", "content": content}],
        temperature=0.0,
        reasoning_effort="none",
    )


def _ask(client: OllamaClient, system: str, content) -> tuple[str, str]:
    """The verdict, asking once more if the first try fails (timeout, server error,
    unreadable answer)."""
    try:
        return _verdict(_chat(client, system, content))
    except AiUnavailable as exc:
        log.info("non-negotiables check failed (%s); trying once more", exc)
        return _verdict(_chat(client, system, content))


class Requirement(NamedTuple):
    """One non-negotiable, and whether photos may settle it when the text doesn't."""

    text: str
    use_photos: bool = True


# Its own question, apart from judging the listing: asked both at once, the model answered
# "FAIL: marketplace is tutti, not facebook marketplace" to "Only for facebook marketplace -
# seller joined before 2026" (live, gemma4:12b, every time). Asked for the list of marketplaces
# it got 20 of 20 wordings right ("ignore this for tutti", "Nur bei Facebook", none named,
# ...); asked "does it apply to tutti?" it missed "Sellers on FB must have joined ...".
_MARKETPLACES = ("facebook", "tutti", "ricardo", "autoscout24", "autolina", "autouncle")
_SCOPE_SYSTEM = (
    f"A buyer searches these second-hand marketplaces: {', '.join(_MARKETPLACES)}. You get one "
    "of the buyer's requirements. Which marketplaces' listings does the buyer want it checked "
    "for? A requirement that names no marketplace is for all of them. One that talks about a "
    "marketplace's listings, sellers or accounts (e.g. 'sellers on X must ...', 'if it's from X "
    "...', 'only X ...', 'ignore unless X') is only for that marketplace. One that excludes a "
    "marketplace is for all the others. 'FB' means facebook. The requirement may be in any "
    "language. Do not judge the requirement itself. Respond with exactly one line: ALL, or the "
    "names of the marketplaces it is for, separated by commas."
)
# (model, requirement) -> the marketplaces it's for, None = all. Doesn't depend on the listing,
# so it's asked once per app run rather than for every listing.
_scopes: dict[tuple[str, str], frozenset[str] | None] = {}


def applies_to(client: OllamaClient, requirement: str, marketplace: str) -> bool:
    """Whether the buyer means this requirement for listings from ``marketplace``, as the
    model understands its wording. An unreadable answer counts as yes (and isn't kept)."""
    key = (getattr(client, "model", ""), requirement)
    if key not in _scopes:
        question = f'REQUIREMENT: "{requirement}"'
        try:
            answer = _chat(client, _SCOPE_SYSTEM, question)
        except AiUnavailable as exc:
            log.info("couldn't ask where a requirement applies (%s); trying once more", exc)
            answer = _chat(client, _SCOPE_SYSTEM, question)
        words = set(re.findall(r"\w+", (answer or "").lower()))
        names = words & set(_MARKETPLACES)
        if ("all" in words) == bool(names):  # neither, or both ("all except ricardo")
            log.warning("can't tell which marketplaces %r is for: %r", requirement, answer)
            return True
        _scopes[key] = frozenset(names) or None
        log.info("%r is for %s", requirement, ", ".join(sorted(names)) or "all marketplaces")
    scope = _scopes[key]
    return scope is None or marketplace in scope


def requirement_lines(requirements: str) -> list[str]:
    """The separate requirements in a non-negotiables text: one per line."""
    return [line.strip() for line in (requirements or "").splitlines() if line.strip()]


def check_non_negotiables(
    client: OllamaClient, listing: Listing, requirements: str | Iterable[Requirement]
) -> tuple[bool, str | None]:
    """Return (passes, reason). ``reason`` is only set when ``passes`` is False.

    A requirement meant for other marketplaces only ("only for Facebook: ...", in any
    wording) is skipped -- see applies_to.

    ``requirements``: one Requirement each, or a plain text with one per line (each may
    use photos). Every one is checked on its own, in order, and the first FAIL rejects
    the listing without checking the rest. All of them are judged from the text first;
    photos are only looked at afterwards, for the ones the text left open that may use
    them -- so a FAIL any requirement's text shows never waits behind photo calls for
    another. One that may not use photos is settled by the text alone. A FAIL seen in the
    photos says which ones: "from photos 1–3: the box says 16 GB of memory".

    Fails OPEN: if an AI call fails twice (model down, timeout, unreadable answer, ...),
    the listing still passes -- an AI hiccup must never silently hide a real match,
    matching this app's "AI never blocks" principle everywhere else. But it isn't passed
    off as checked either: ``listing.not_checked`` then says what went wrong, and is shown
    with the match. After an unreadable answer the other requirements are still checked (and
    can still reject it); a server that doesn't answer ends the check, as each further
    request could wait out the whole timeout. A requirement neither the text nor the photos settle gets the benefit of the doubt.
    """
    listing.not_checked = None
    if isinstance(requirements, str):
        requirements = [Requirement(line) for line in requirement_lines(requirements)]
    lines = [Requirement(text.strip(), use_photos) for text, use_photos in requirements if text.strip()]
    if not lines:
        return True, None

    def facts(requirement: str) -> str:
        return f'LISTING DATA:\n{listing.as_key_value_text}\n\nBUYER\'S NON-NEGOTIABLE REQUIREMENT: "{requirement}"'

    # Photos download a batch at a time, in parallel, and the next batch downloads while
    # the model looks at the current one. Nothing is downloaded before the text step: it
    # settles most listings on its own. Downloaded photos are reused for the next line.
    urls = listing.image_urls
    batches = [urls[start : start + _PHOTOS_PER_CALL] for start in range(0, len(urls), _PHOTOS_PER_CALL)]
    downloads = ThreadPoolExecutor(max_workers=_PHOTOS_PER_CALL, thread_name_prefix="photos")
    fetched: dict[int, list[Future]] = {}

    def photos(i: int) -> list[tuple[int, str]]:
        """Batch ``i``'s photos that downloaded, as (number in the listing, from 1; data URI)."""
        for j in (i, i + 1):  # this batch, and the next one in the background
            if j < len(batches) and j not in fetched:
                fetched[j] = [downloads.submit(_image_data_uri, url) for url in batches[j]]
        first = i * _PHOTOS_PER_CALL + 1
        return [(first + k, uri) for k, f in enumerate(fetched[i]) if (uri := f.result())]

    unread: list[str] = []  # requirements the model gave no readable answer to

    try:
        open_lines: list[tuple[str, str]] = []  # (requirement, what the text doesn't say)
        for requirement, use_photos in lines:
            if not applies_to(client, requirement, listing.marketplace):
                continue
            try:
                kind, detail = _ask(client, _TEXT_SYSTEM, facts(requirement))
            except UnreadableAnswer as exc:
                log.warning("%r not checked for %s: %s", requirement, listing.url, exc)
                unread.append(requirement)
                continue
            if kind == "FAIL":
                return False, detail or f"doesn't meet: {requirement}"
            if kind == "UNKNOWN" and use_photos:
                open_lines.append((requirement, detail))

        # The text left these open: look at the photos, a few at a time, until one batch
        # settles it.
        for requirement, detail in open_lines:
            unsettled = f"\n\nNOT SETTLED BY THE TEXT: {detail}" if detail else ""
            for i in range(len(batches)):
                images = photos(i)
                if not images:
                    continue
                content = [{"type": "text", "text": facts(requirement) + unsettled}] + [
                    {"type": "image_url", "image_url": {"url": uri}} for _, uri in images
                ]
                try:
                    kind, detail_from_photos = _ask(client, _PHOTO_SYSTEM, content)
                except UnreadableAnswer as exc:
                    log.warning("%r not checked for %s: %s", requirement, listing.url, exc)
                    unread.append(requirement)
                    break
                if kind == "FAIL":
                    seen_in = _photo_numbers([number for number, _ in images])
                    why = detail_from_photos or f"doesn't meet: {requirement}"
                    return False, f"from {seen_in}: {why}"
                if kind == "PASS":
                    break
    except AiUnavailable as exc:
        log.warning("non-negotiables check skipped for %s (%s): %s", listing.url, listing.title, exc)
        listing.not_checked = f"AI check failed: {exc}"
        return True, None
    finally:
        # Don't wait for a next batch nobody will look at.
        downloads.shutdown(wait=False, cancel_futures=True)

    if unread:
        listing.not_checked = "AI gave no clear answer for: " + "; ".join(unread)
    return True, None
