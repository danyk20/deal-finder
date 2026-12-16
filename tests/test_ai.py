from __future__ import annotations

import threading

import httpx
import pytest

from deal_finder.adapters.base import Listing
from deal_finder.ai import enrich_listing
from deal_finder.ai.client import AiUnavailable
from deal_finder.ai.dealbreakers import Requirement, check_non_negotiables
from deal_finder.ai.questions import answer_questions
from deal_finder.ai.translate import translate_text
from deal_finder.config import Settings


class StubClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.messages: list[list[dict]] = []
        self.kwargs: list[dict] = []

    def chat(self, messages, **kwargs):
        self.calls += 1
        self.messages.append(messages)
        self.kwargs.append(kwargs)
        return self.responses.pop(0)


class RaisingClient:
    def chat(self, messages, **kwargs):
        raise AiUnavailable("server down")


def _listing():
    return Listing(marketplace="demo", external_id="1", url="http://x", title="t",
                   description="Sehr gepflegt, Abholung in Zürich.")


def _listing_with_attributes():
    return Listing(
        marketplace="demo", external_id="1", url="http://x", title="Tesla Model S",
        description="Sehr gepflegt.",  # mileage/fuel deliberately NOT mentioned here
        price=38900, location="Zürich",
        attributes={"year": 2017, "mileage_km": 95000, "fuel": "electric"},
    )


def test_translate_skips_when_source_matches_target():
    client = StubClient([])
    assert translate_text(client, "Already English", source_language="en") == "Already English"
    assert client.calls == 0


def test_translate_calls_model():
    client = StubClient(["Very well maintained."])
    assert translate_text(client, "Sehr gepflegt.") == "Very well maintained."


def test_translate_to_custom_target_language():
    client = StubClient(["Très bien entretenue."])
    out = translate_text(client, "Very well maintained.", target_language="French")
    assert out == "Très bien entretenue."
    system_prompt = client.messages[0][0]["content"]
    assert "French" in system_prompt


def test_translate_skips_when_source_matches_custom_target():
    client = StubClient([])
    assert translate_text(client, "Sehr gepflegt.", source_language="de", target_language="German") == "Sehr gepflegt."
    assert client.calls == 0


def test_translate_asks_without_reasoning():
    """With reasoning on, gemma4 took over 4 minutes per translation (live) -- past the
    timeout, which drops the translation and every answer."""
    client = StubClient(["Very well maintained."])
    translate_text(client, "Sehr gepflegt.")
    assert client.kwargs[0]["reasoning_effort"] == "none"


def test_questions_ask_without_reasoning():
    client = StubClient(["Good", "Fine"])
    answer_questions(client, "desc", ["Condition?", "Pickup?"])
    assert [k["reasoning_effort"] for k in client.kwargs] == ["none", "none"]


def test_questions_one_call_per_question():
    client = StubClient(["Yes, looks great", "not stated"])
    out = answer_questions(client, "desc", ["Condition?", "Pickup?"])
    assert out["Condition?"] == "Yes, looks great"
    assert out["Pickup?"] == "not stated"
    assert client.calls == 2


def test_questions_reports_progress():
    client = StubClient(["Good", "Fine"])
    seen = []
    answer_questions(
        client, "desc", ["Condition?", "Pickup?"],
        on_progress=lambda i, total, q: seen.append((i, total, q)),
    )
    assert seen == [(1, 2, "Condition?"), (2, 2, "Pickup?")]


def test_enrich_disabled():
    en = enrich_listing(Settings(ai_enabled=False), _listing(), ["Q?"])
    assert en.ai_used is False
    assert "disabled" in en.note


def test_enrich_graceful_when_model_down():
    en = enrich_listing(Settings(smtp_host="x"), _listing(), ["Q?"], client=RaisingClient())
    assert en.ai_used is False
    assert "unavailable" in en.note
    assert en.answers["Q?"] == "not stated"


def test_enrich_success():
    client = StubClient(["English translation.", "Perfect"])
    en = enrich_listing(Settings(smtp_host="x"), _listing(), ["Condition?"], client=client)
    assert en.ai_used is True
    assert en.translated_description == "English translation."
    assert en.answers["Condition?"] == "Perfect"


def test_listing_as_key_value_text_includes_structured_fields():
    text = _listing_with_attributes().as_key_value_text
    assert "mileage_km: 95000" in text
    assert "fuel: electric" in text
    assert "year: 2017" in text
    assert "price: 38900" in text
    assert "location: Zürich" in text


def test_enrich_questions_can_see_fields_missing_from_description():
    """The mileage/fuel facts live only in `attributes`, never in `description` -- make
    sure the question call's prompt actually contains them, not just the description."""
    client = StubClient(["English translation.", "95000 km, electric"])
    en = enrich_listing(
        Settings(smtp_host="x"), _listing_with_attributes(), ["What's the mileage and fuel type?"],
        client=client,
    )
    question_call = client.messages[1]
    user_content = question_call[1]["content"]
    assert "mileage_km: 95000" in user_content
    assert "fuel: electric" in user_content
    assert en.answers["What's the mileage and fuel type?"] == "95000 km, electric"


def test_check_non_negotiables_blank_requirement_skips_call():
    client = StubClient([])
    passed, reason = check_non_negotiables(client, _listing(), "   ")
    assert passed is True and reason is None
    assert client.calls == 0


def test_check_non_negotiables_pass():
    client = StubClient(["PASS"])
    passed, reason = check_non_negotiables(client, _listing(), "must be green")
    assert passed is True and reason is None


def test_check_non_negotiables_fail_extracts_reason():
    client = StubClient(["FAIL: the car is red, not green"])
    passed, reason = check_non_negotiables(client, _listing(), "must be green")
    assert passed is False
    assert reason == "the car is red, not green"


def test_check_non_negotiables_fails_open_on_ai_unavailable():
    passed, reason = check_non_negotiables(RaisingClient(), _listing(), "must be green")
    assert passed is True and reason is None


class FakeImageResponse:
    def __init__(self, content=b"\xff\xd8\xfffakejpegbytes", content_type="image/jpeg", status_code=200):
        self.content = content
        self.headers = {"content-type": content_type}
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=self)


def _photos(monkeypatch, n):
    fetched = []

    def fake_get(url, **kw):
        fetched.append(url)
        return FakeImageResponse()

    monkeypatch.setattr("deal_finder.ai.dealbreakers.httpx.get", fake_get)
    listing = _listing_with_attributes()
    listing.image_urls = [f"https://x/photo{i}.jpg" for i in range(1, n + 1)]
    return listing, fetched


def _image_parts(message):
    content = message[1]["content"]
    return [] if isinstance(content, str) else [p for p in content if p.get("type") == "image_url"]


def test_check_non_negotiables_decides_from_text_alone_without_photos(monkeypatch):
    """The regression: a listing saying "8 GB RAM" passed "more than 32 GB of RAM", because
    sending all its photos made the model time out (-> fail open) or ignore the text. The
    text is judged first, and photos aren't even downloaded when it settles the question."""
    listing, fetched = _photos(monkeypatch, 5)
    client = StubClient(["FAIL: only 8 GB of RAM"])
    passed, reason = check_non_negotiables(client, listing, "Must have more than 32 GB of RAM")
    assert (passed, reason) == (False, "only 8 GB of RAM")
    assert client.calls == 1 and not _image_parts(client.messages[0]) and fetched == []
    assert "mileage_km: 95000" in client.messages[0][1]["content"]
    assert "Must have more than 32 GB of RAM" in client.messages[0][1]["content"]


def test_check_non_negotiables_text_pass_skips_photos(monkeypatch):
    listing, fetched = _photos(monkeypatch, 5)
    client = StubClient(["PASS"])
    assert check_non_negotiables(client, listing, "must be electric") == (True, None)
    assert client.calls == 1 and fetched == []


def test_check_non_negotiables_unknown_looks_at_photos_in_batches_of_3(monkeypatch):
    """Ollama's OpenAI-compatible endpoint rejects remote image_url values outright, so
    every photo must be fetched and inlined as a base64 data: URI -- not passed through
    as the marketplace's original URL. A few per call: 5 at once confused the model."""
    listing, fetched = _photos(monkeypatch, 7)
    client = StubClient(["UNKNOWN: the colour isn't stated", "UNKNOWN", "FAIL: the car is red"])
    assert check_non_negotiables(client, listing, "must be green") == (False, "from photos 4–6: the car is red")
    assert [len(_image_parts(m)) for m in client.messages] == [0, 3, 3]  # never shown the 7th
    # The 7th may have been downloading while the model looked at photos 4-6.
    assert {f"https://x/photo{i}.jpg" for i in range(1, 7)} <= set(fetched) <= set(listing.image_urls)
    photo_call = client.messages[1][1]["content"]
    assert _image_parts(client.messages[1])[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    text = next(p for p in photo_call if p.get("type") == "text")["text"]
    assert "must be green" in text and "NOT SETTLED BY THE TEXT: the colour isn't stated" in text


def test_check_non_negotiables_without_photos_the_text_is_final(monkeypatch):
    """A requirement's "use photos" off: the text leaving it open passes it, and no photo
    is even downloaded."""
    listing, fetched = _photos(monkeypatch, 7)
    client = StubClient(["UNKNOWN: colour"])
    assert check_non_negotiables(client, listing, [Requirement("must be green", use_photos=False)]) == (True, None)
    assert client.calls == 1 and fetched == []


def test_check_non_negotiables_photos_only_for_the_requirements_that_may_use_them(monkeypatch):
    listing, _ = _photos(monkeypatch, 3)
    client = StubClient(["UNKNOWN: colour", "UNKNOWN: rust", "FAIL: rust on the sills"])
    requirements = [Requirement("must be green", use_photos=False), Requirement("no visible rust")]
    assert check_non_negotiables(client, listing, requirements) == (False, "from photos 1–3: rust on the sills")
    assert [len(_image_parts(m)) for m in client.messages] == [0, 0, 3]
    assert "no visible rust" in _user_text(client.messages[2]) and "green" not in _user_text(client.messages[2])


def test_check_non_negotiables_with_photos_every_open_line_gets_them(monkeypatch):
    """The regression: the model itself used to say whether a photo could settle a line,
    and said no for the RAM of a Mac mini whose box, in photo 2, read "16GB unified
    memory" -- it passed "> 31 GB RAM" without a photo being looked at. A rejection from
    the photos says which ones showed it."""
    listing, _ = _photos(monkeypatch, 4)
    client = StubClient(["UNKNOWN: amount of RAM", "FAIL: the box says 16GB unified memory"])
    assert check_non_negotiables(client, listing, "> 31 GB RAM") == (
        False, "from photos 1–3: the box says 16GB unified memory"
    )
    assert "NOT SETTLED BY THE TEXT: amount of RAM" in _user_text(client.messages[1])
    assert "PHOTO" not in client.messages[0][0]["content"].upper()  # the text step isn't asked about photos


def test_check_non_negotiables_names_only_the_photos_shown(monkeypatch):
    listing, _ = _photos(monkeypatch, 3)

    def get(url, **kw):
        if url.endswith("photo2.jpg"):
            raise httpx.HTTPError("boom")
        return FakeImageResponse()

    monkeypatch.setattr("deal_finder.ai.dealbreakers.httpx.get", get)
    client = StubClient(["UNKNOWN: colour", "FAIL: the car is red"])
    assert check_non_negotiables(client, listing, "must be green") == (False, "from photos 1, 3: the car is red")
    listing.image_urls = listing.image_urls[:1]
    client = StubClient(["UNKNOWN: colour", "FAIL: the car is red"])
    assert check_non_negotiables(client, listing, "must be green") == (False, "from photo 1: the car is red")


def test_check_non_negotiables_downloads_next_photos_while_the_model_looks(monkeypatch):
    listing, fetched = _photos(monkeypatch, 6)
    fourth = threading.Event()
    real_get = __import__("deal_finder.ai.dealbreakers", fromlist=["httpx"]).httpx.get

    def get(url, **kw):
        if url.endswith("photo4.jpg"):
            fourth.set()
        return real_get(url, **kw)

    monkeypatch.setattr("deal_finder.ai.dealbreakers.httpx.get", get)
    seen_during_first_photo_call = []

    class Client(StubClient):
        def chat(self, messages, **kwargs):
            if self.calls == 1:  # the first photo call
                seen_during_first_photo_call.append(fourth.wait(timeout=5))
            return super().chat(messages, **kwargs)

    check_non_negotiables(Client(["UNKNOWN: colour", "UNKNOWN", "PASS"]), listing, "must be green")
    assert seen_during_first_photo_call == [True]


def _user_text(message):
    content = message[1]["content"]
    return content if isinstance(content, str) else next(p["text"] for p in content if p.get("type") == "text")


def test_check_non_negotiables_judges_each_line_on_its_own():
    """The bug: judged together, "must be green and have free supercharging" against a
    listing saying only "green" came back "FAIL: no free supercharging"."""
    client = StubClient(["PASS", "UNKNOWN: free supercharging"])
    requirements = "\n  must be green \n\nhave free supercharging\n"
    assert check_non_negotiables(client, _listing(), requirements) == (True, None)
    assert client.calls == 2  # blank lines aren't requirements
    first, second = (_user_text(m) for m in client.messages)
    assert "must be green" in first and "supercharging" not in first
    assert "have free supercharging" in second and "green" not in second


def test_check_non_negotiables_stops_at_the_first_fail():
    client = StubClient(["PASS", "FAIL: visible rust on the doors", "PASS"])
    requirements = "must be green\nno visible rust\nfree supercharging"
    assert check_non_negotiables(client, _listing(), requirements) == (False, "visible rust on the doors")
    assert client.calls == 2  # the third line is never asked about


def test_check_non_negotiables_reads_every_line_before_any_photo(monkeypatch):
    """A FAIL the text shows for a later line doesn't wait behind photo calls for an
    earlier line the text left open."""
    listing, fetched = _photos(monkeypatch, 6)
    client = StubClient(["UNKNOWN: colour", "FAIL: only 8 GB of RAM"])
    requirements = "must be green\nmore than 32 GB of RAM"
    assert check_non_negotiables(client, listing, requirements) == (False, "only 8 GB of RAM")
    assert client.calls == 2 and fetched == []


def test_check_non_negotiables_photos_settle_each_open_line_in_turn(monkeypatch):
    listing, fetched = _photos(monkeypatch, 3)
    client = StubClient([
        "UNKNOWN: colour", "UNKNOWN: rust",  # text, both lines
        "PASS", "FAIL: rust on the sills",  # photos: green confirmed, then rust seen
    ])
    result = check_non_negotiables(client, listing, "must be green\nno visible rust")
    assert result == (False, "from photos 1–3: rust on the sills")
    assert [len(_image_parts(m)) for m in client.messages] == [0, 0, 3, 3]
    assert "no visible rust" in _user_text(client.messages[3]) and "green" not in _user_text(client.messages[3])
    assert sorted(fetched) == sorted(listing.image_urls)  # downloaded once, reused


def test_check_non_negotiables_quotes_the_requirement_and_gives_todays_date():
    """A line starting with ">" read as quote formatting ("> M1" became "must be an M1"),
    and without today's date gemma4 rejected an M6 Mac mini as a typo for M2 or M4."""
    from datetime import date

    client = StubClient(["PASS"])
    check_non_negotiables(client, _listing(), "> M1")
    system, user = client.messages[0][0]["content"], _user_text(client.messages[0])
    assert 'REQUIREMENT: "> M1"' in user
    assert "{today}" not in system and f"{date.today():%B %Y}" in system


def test_check_non_negotiables_photos_can_confirm(monkeypatch):
    listing, _ = _photos(monkeypatch, 4)
    client = StubClient(["UNKNOWN: colour", "PASS"])
    assert check_non_negotiables(client, listing, "must be green") == (True, None)
    assert client.calls == 2


def test_check_non_negotiables_unknown_everywhere_gets_the_benefit_of_the_doubt(monkeypatch):
    listing, _ = _photos(monkeypatch, 4)
    client = StubClient(["UNKNOWN: colour", "UNKNOWN", "UNKNOWN"])
    assert check_non_negotiables(client, listing, "must be green") == (True, None)
    assert client.calls == 3


def test_check_non_negotiables_unknown_without_photos_passes():
    client = StubClient(["UNKNOWN: colour"])
    assert check_non_negotiables(client, _listing(), "must be green") == (True, None)
    assert client.calls == 1


def test_check_non_negotiables_skips_unfetchable_photo(monkeypatch):
    """A broken image link must never abort the whole check -- just proceed without it."""
    monkeypatch.setattr(
        "deal_finder.ai.dealbreakers.httpx.get",
        lambda url, **kw: (_ for _ in ()).throw(httpx.HTTPError("boom")),
    )
    listing = _listing_with_attributes()
    listing.image_urls = ["https://x/broken.jpg"]
    client = StubClient(["UNKNOWN: colour"])
    passed, reason = check_non_negotiables(client, listing, "must be green")
    assert passed is True
    assert client.calls == 1  # no photo call with zero photos


@pytest.mark.parametrize(
    "answer, expected",
    [
        ("**FAIL**: only 8 GB of RAM", (False, "only 8 GB of RAM")),
        ("Verdict: FAIL: only 8 GB of RAM", (False, "only 8 GB of RAM")),
        ("fail - only 8 GB", (False, "- only 8 GB")),
        ("**PASS**", (True, None)),
        ("FAIL: 24GB RAM is not > 31 GB RAM", (False, "24GB RAM is not > 31 GB RAM")),
        ("> FAIL: only 8 GB of RAM", (False, "only 8 GB of RAM")),
        ("", (True, None)),  # unreadable -> logged, fails open (not a silent PASS verdict)
    ],
)
def test_check_non_negotiables_reads_verdict_robustly(answer, expected):
    # (the answer twice: an unreadable one is asked for once more)
    assert check_non_negotiables(StubClient([answer, answer]), _listing(), "more than 32 GB of RAM") == expected


def test_check_non_negotiables_asks_without_reasoning():
    seen = {}

    class Client(StubClient):
        def chat(self, messages, **kwargs):
            seen.update(kwargs)
            return super().chat(messages, **kwargs)

    check_non_negotiables(Client(["PASS"]), _listing(), "must be green")
    assert seen["reasoning_effort"] == "none"


def test_enrich_reports_progress():
    client = StubClient(["English translation.", "Perfect"])
    seen = []
    enrich_listing(
        Settings(smtp_host="x"), _listing(), ["Condition?"], client=client,
        on_progress=seen.append,
    )
    assert seen[0] == "translating description to English"
    assert "Condition?" in seen[1]


def test_enrich_uses_configured_target_language():
    client = StubClient(["Sehr gut.", "Gut"])
    en = enrich_listing(
        Settings(smtp_host="x", ai_translate_to="German"), _listing(), ["Condition?"], client=client,
    )
    assert en.translated_description == "Sehr gut."
    system_prompt = client.messages[0][0]["content"]
    assert "German" in system_prompt


class FlakyClient(StubClient):
    """Raises for a None response."""

    def chat(self, messages, **kwargs):
        answer = super().chat(messages, **kwargs)
        if answer is None:
            raise AiUnavailable("timed out")
        return answer


def test_check_non_negotiables_tries_once_more_after_an_error():
    listing = _listing()
    assert check_non_negotiables(FlakyClient([None, "FAIL: red"]), listing, "must be green") == (False, "red")
    assert check_non_negotiables(FlakyClient([None, "PASS"]), listing, "must be green") == (True, None)
    assert listing.not_checked is None


def test_check_non_negotiables_marks_a_listing_it_could_not_check():
    listing, client = _listing(), FlakyClient([None, None])
    assert check_non_negotiables(client, listing, "must be green\nno rust") == (True, None)
    assert client.calls == 2  # a server that doesn't answer isn't asked about the next line
    assert listing.not_checked == "AI check failed: timed out"


def test_check_non_negotiables_unreadable_answer_still_checks_the_other_lines():
    listing = _listing()
    assert check_non_negotiables(StubClient(["hm", "hm", "FAIL: rust"]), listing, "green\nno rust") == (False, "rust")
    assert check_non_negotiables(StubClient(["hm", "hm", "PASS"]), listing, "green\nno rust") == (True, None)
    assert listing.not_checked == "AI gave no clear answer for: green"


def test_listing_as_key_value_text_has_the_whole_scraper_record():
    listing = _listing_with_attributes()
    listing.raw = {
        "seller": {"city": "Lindau", "features": []}, "hadAccident": False, "doors": 5, "seats": 5, "vin": None,
        "properties": [{"label": "Marke", "text": "TESLA"}], "images": ["https://x/1.jpg?w=2"],
        "body": listing.description, "new_field": "kept",
    }
    lines = listing.as_key_value_text.splitlines()
    assert lines[0] == "marketplace: demo"
    for line in ("seller.city: Lindau", "hadAccident: False", "doors: 5", "seats: 5",
                 "properties: label=Marke, text=TESLA", "new_field: kept"):
        assert line in lines
    assert not any(line.startswith(("vin", "images", "seller.features")) for line in lines)


@pytest.mark.scope_question
def test_requirement_for_another_marketplace_is_skipped_and_asked_about_once():
    client = StubClient(["facebook, tutti", "ALL", "FAIL: rust"])
    assert check_non_negotiables(client, _listing(), "only for facebook: old account\nno rust") == (False, "rust")
    again = StubClient(["PASS"])  # both answers are remembered: only "no rust" is judged
    assert check_non_negotiables(again, _listing(), "only for facebook: old account\nno rust") == (True, None)


@pytest.mark.scope_question
def test_requirement_for_this_marketplace_is_checked():
    listing = Listing(marketplace="facebook", external_id="1", url="u", title="t")
    assert check_non_negotiables(StubClient(["facebook", "FAIL: new"]), listing, "FB: old account") == (False, "new")


@pytest.mark.scope_question
def test_unclear_scope_still_checks_the_requirement():
    assert check_non_negotiables(StubClient(["hm", "FAIL: rust"]), _listing(), "no rust") == (False, "rust")


@pytest.mark.scope_question
def test_scope_question_failing_marks_the_listing_not_checked():
    listing = _listing()
    assert check_non_negotiables(RaisingClient(), listing, "no rust") == (True, None)
    assert listing.not_checked == "AI check failed: server down"
