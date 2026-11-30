"""Prosedür dosyasının doğrulanması, eşik ve aday sayısı."""

import pytest

from cribrum.core.runbooks import RunbookError, RunbookIndex, parse_runbooks

HEADER = 'notice = "örnek"\nmin_score = 0.1\n'


def item(
    runbook_id: str = "AB-01",
    title: str = '"Disk dolu"',
    symptoms: str = '["yer yok"]',
    action: str = '"temizle"',
) -> str:
    return (
        f'[[runbook]]\nid = "{runbook_id}"\ntitle = {title}\n'
        f"symptoms = {symptoms}\naction = {action}\n"
    )


def parse(text: str):
    return parse_runbooks(text.encode("utf-8"))


def test_valid_file_is_parsed():
    pack = parse(HEADER + item() + item("AB-02", title='" Kuyruk "'))

    assert (pack.notice, pack.min_score) == ("örnek", 0.1)
    assert [r.id for r in pack.runbooks] == ["AB-01", "AB-02"]
    assert pack.runbooks[1].title == "Kuyruk"
    assert pack.runbooks[0].symptoms == ("yer yok",)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (HEADER + item() + item(), "Duplicate runbook id: AB-01"),
        (HEADER + item("ab-1"), "invalid id"),
        (HEADER + item(""), "id must be non-empty"),
        (HEADER + item(title='"  "'), "AB-01: title"),
        (HEADER + item(action='""'), "AB-01: action"),
        (HEADER + item(action="5"), "AB-01: action"),
        (HEADER + item(symptoms="[]"), "symptoms must be a non-empty list"),
        (HEADER + item(symptoms='"yer yok"'), "symptoms must be a non-empty list"),
        (HEADER + item(symptoms='["yer", " "]'), "AB-01: symptom"),
        (HEADER + '[[runbook]]\nid = "AB-01"\n', "missing field"),
        (HEADER + item() + 'extra = "x"\n', "unknown field"),
        (HEADER, "missing field.*runbook"),
        (HEADER + "runbook = []\n", "non-empty list"),
        (HEADER + "runbook = [1]\n", "must be a table"),
        ("min_score = 1\n" + item(), "missing field.*notice"),
        ('notice = ""\nmin_score = 1\n' + item(), "notice"),
        ('notice = "n"\n' + item(), "missing field.*min_score"),
        ('notice = "n"\nmin_score = 0\n' + item(), "min_score"),
        ('notice = "n"\nmin_score = true\n' + item(), "min_score"),
        ('notice = "n"\nmin_score = nan\n' + item(), "min_score"),
        ('notice = "n"\nmin_score = "2"\n' + item(), "min_score"),
        ("bozuk = [", "not valid UTF-8 TOML"),
    ],
)
def test_invalid_file_is_rejected(text, message):
    with pytest.raises(RunbookError, match=message):
        parse(text)


def test_non_utf8_file_is_rejected():
    with pytest.raises(RunbookError, match="not valid UTF-8 TOML"):
        parse_runbooks(b"\xff\xfe")


def test_at_most_three_matches_best_first():
    pack = parse(HEADER + "".join(item(f"AB-0{n}") for n in range(1, 6)))

    result = RunbookIndex(pack).search("disk dolu")

    assert [m.runbook.id for m in result.matches] == ["AB-01", "AB-02", "AB-03"]
    assert result.best_score == result.matches[0].score > 0
    assert not result.no_procedure


def test_score_below_threshold_means_no_procedure():
    text = HEADER + item() + item("AB-02", title='"Kuyruk"', symptoms='["birikme"]')
    score = RunbookIndex(parse(text)).search("disk").best_score

    at = RunbookIndex(parse(text.replace("0.1", repr(score)))).search("disk")
    below = RunbookIndex(parse(text.replace("0.1", repr(score + 0.01)))).search("disk")

    assert [m.runbook.id for m in at.matches] == ["AB-01"]
    assert below.no_procedure and below.matches == ()
    assert below.best_score == score


def test_text_without_shared_words_scores_zero():
    result = RunbookIndex(parse(HEADER + item())).search("bambaşka")

    assert result.no_procedure and result.best_score == 0.0


def test_action_is_not_searched():
    assert RunbookIndex(parse(HEADER + item())).search("temizle").no_procedure
