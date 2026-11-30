"""Issue takip adaptörü: eşleme, pull request reddi, kişisel veri, etiketten tür."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from cribrum.adapters import IssueTrackerAdapter
from cribrum.core.adapter import Normalized, Rejected, normalize
from cribrum.core.schema import BODY_MAX_CHARS, RawRecord

T0 = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)


def issue(**overrides):
    obj = {
        "number": 7,
        "title": "Portal hatası",
        "state": "open",
        "created_at": "2026-11-20T08:00:00Z",
        "updated_at": "2026-11-20T09:00:00Z",
        "closed_at": None,
        "html_url": "https://github.com/example-org/example-repo/issues/7",
        "comments": 2,
        "labels": [],
        "user": {"login": "synthetic-author"},
        "body": "Metin",
    }
    obj.update(overrides)
    return {k: v for k, v in obj.items() if v is not ...}


def run(entities, obj_or_text, *, received_at=T0):
    content = obj_or_text if isinstance(obj_or_text, str) else json.dumps(obj_or_text)
    raw = RawRecord(source_id="gh-a", content=content, received_at=received_at)
    return normalize(raw, [IssueTrackerAdapter(entities)])


@pytest.fixture
def fixture_signals(entities, all_fixture_records):
    results = [
        normalize(r, [IssueTrackerAdapter(entities)]) for r in all_fixture_records["issue_tracker"]
    ]
    assert all(isinstance(r, Normalized) for r in results)
    return [r.signal for r in results]


def test_fixture_issue_is_mapped(fixture_signals):
    s = fixture_signals[0]

    assert s.title == "e-Arşiv portalına giriş yapılamıyor"
    assert s.kind == "error"  # "type: bug"
    assert s.entity == "auth"  # başlıktaki "giriş"
    assert s.occurred_at == datetime(2026, 11, 20, 8, 15, tzinfo=UTC)
    assert s.dedup_key == "synthetic-issue_tracker:101"
    assert s.attributes["state"] == "open"
    assert s.attributes["comments"] == 3
    assert s.attributes["labels"] == "type: bug"


def test_people_never_reach_the_signal(fixture_signals):
    dumped = fixture_signals[0].model_dump_json()

    for secret in ("synthetic-user-1", "synthetic-maintainer", "avatar", "10000000146"):
        assert secret not in dumped
    assert "destek@example.com" not in dumped
    assert "0532 123 45 67" not in dumped


def test_code_block_is_preserved_while_identifiers_are_masked(fixture_signals):
    body = fixture_signals[0].body

    assert "[kullanıcı] bakabilir" in body  # düz metindeki anma
    assert "// @throws Exception" in body  # kod bloğundaki ifade korunur
    assert "`@login`" in body  # satır içi kod korunur
    assert '$client->setCredentials("[kimlik-no]", "gizli");' in body
    assert "[email]" in body and "[telefon]" in body


@pytest.mark.parametrize("char", ["­", "​", "\x00"])
def test_identifiers_split_by_invisible_characters_are_masked(entities, char):
    result = run(
        entities,
        issue(
            title=f"Arayan 05{char}32 123 45 67",
            body=f"@ve{char}li yazdı: ali{char}@example.com, TC 100000{char}00146, "
            f"VKN 1234{char}567890",
        ),
    )

    assert isinstance(result, Normalized)
    s = result.signal
    assert s.title == "Arayan [telefon]"
    assert s.body == "[kullanıcı] yazdı: [email], TC [kimlik-no], VKN [vergi-no]"
    assert s.provenance.adapter_version == "1.1"


def test_title_of_invisible_characters_only_is_rejected(entities):
    result = run(entities, issue(title="​­"))

    assert isinstance(result, Rejected) and result.reason == "invalid_output"


def test_vkn_with_context_is_masked_and_label_gives_kind(fixture_signals):
    s = fixture_signals[1]

    assert "VKN: [vergi-no]" in s.body
    assert s.kind == "info"  # "istek"
    assert s.attributes["state_reason"] == "completed"
    assert s.attributes["closed_at"] == "2026-11-19T10:00:00+03:00"
    assert s.occurred_at == datetime(2026, 11, 18, 9, 0, tzinfo=UTC)


def test_null_body_and_entity_from_title(fixture_signals):
    s = fixture_signals[2]

    assert s.body == ""
    assert s.entity == "payment"
    assert s.kind == "unknown"


@pytest.mark.parametrize(
    ("labels", "kind"),
    [
        (["bug"], "error"),
        (["kind/bug"], "error"),
        (["Hata"], "error"),
        (["incident", "bug"], "outage"),  # öncelik sırası
        (["performance"], "degradation"),
        (["Performans"], "degradation"),
        (["enhancement"], "info"),
        (["soru"], "info"),
        (["wontfix"], "unknown"),
        (["debugging"], "unknown"),  # kelime bazlı, alt dize değil
    ],
)
def test_kind_from_labels(entities, labels, kind):
    obj = issue(labels=[{"name": name} for name in labels])

    assert run(entities, obj).signal.kind == kind


def test_plain_string_labels_are_accepted(entities):
    assert run(entities, issue(labels=["bug"])).signal.kind == "error"


def test_entity_from_label(entities):
    assert run(entities, issue(labels=[{"name": "auth"}])).signal.entity == "auth"


def test_pull_request_is_rejected_with_reason(entities):
    result = run(entities, issue(pull_request={"url": "https://example.com/pr/7"}))

    assert isinstance(result, Rejected)
    assert (result.reason, result.detail) == ("parse_error", "pull request, not an issue")


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"title": ""}, "parse_error"),
        ({"state": "merged"}, "parse_error"),
        ({"number": "7"}, "parse_error"),
        ({"number": True}, "parse_error"),
        ({"number": 0}, "parse_error"),
        ({"created_at": "2026-11-20T08:00:00"}, "parse_error"),
        ({"labels": "bug"}, "parse_error"),
        ({"body": 42}, "parse_error"),
        ({"html_url": ...}, "no_adapter"),
    ],
)
def test_invalid_issues_are_rejected(entities, overrides, reason):
    assert run(entities, issue(**overrides)).reason == reason


@pytest.mark.parametrize("content", ['{"number": 7, "title": ', "", "[]", "metin"])
def test_broken_or_empty_input_is_rejected_not_crashed(entities, content):
    assert isinstance(run(entities, content), Rejected)


def test_turkish_and_long_body(entities):
    s = run(entities, issue(body="Çöküş ğüşıöç İĞÜŞÖÇ " + "x" * BODY_MAX_CHARS)).signal

    assert s.body.startswith("Çöküş ğüşıöç İĞÜŞÖÇ")
    assert len(s.body) == BODY_MAX_CHARS
    assert s.truncated is True


def test_same_issue_later_keeps_id_and_new_comment_makes_a_new_record(entities):
    first = run(entities, issue())
    again = run(entities, issue(), received_at=T0 + timedelta(hours=3))
    commented = run(entities, issue(comments=3, updated_at="2026-11-20T10:00:00Z"))

    assert first.signal.id == again.signal.id
    assert commented.signal.id != first.signal.id
    assert commented.signal.dedup_key == first.signal.dedup_key
