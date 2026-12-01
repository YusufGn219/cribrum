"""Acil ipucu istemde: adaptörün notu güvenilir bölümde durur, tekrar etmez; yoksa istem aynı."""

from datetime import UTC, datetime, timedelta

from cribrum.packs import load_pack
from cribrum.store import IncidentSignal
from cribrum.triage.prompt import build_prompt, build_urgent_prompt

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
CARDS = load_pack("fleet").runbooks[:2]
NOTES = {"fleet-src": "FİLO İPUCU", "depot-src": "DEPO İPUCU"}


def note_for(source_id: str, source_type: str) -> str:
    return NOTES.get(source_id, "")


def signal(number: int, source_id: str, source_type: str = "support_form", kind: str = "complaint"):
    return IncidentSignal(
        f"{number:064x}",
        source_id,
        source_type,
        kind,
        "unknown",
        T0 + timedelta(minutes=number),
        f"başlık {number}",
        "gövde",
    )


def instructions(text: str) -> str:
    return text.split("\n<sinyaller>\n")[0]


def test_note_is_added_after_the_urgent_definition_and_outside_the_data():
    prompt = build_urgent_prompt([signal(1, "fleet-src")], note_for)

    assert prompt is not None
    assert instructions(prompt.text).count("FİLO İPUCU") == 1
    assert "FİLO İPUCU" not in prompt.text.split("\n<sinyaller>\n")[1]


def test_card_prompt_gets_the_note_too():
    prompt = build_prompt([signal(1, "fleet-src")], CARDS, note_for)

    assert instructions(prompt.text).count("FİLO İPUCU") == 1


def test_same_note_is_not_repeated_and_different_notes_are_both_given():
    same = build_urgent_prompt([signal(1, "fleet-src"), signal(2, "fleet-src")], note_for)
    both = build_urgent_prompt([signal(1, "fleet-src"), signal(2, "depot-src")], note_for)

    assert instructions(same.text).count("FİLO İPUCU") == 1
    assert "FİLO İPUCU" in both.text and "DEPO İPUCU" in both.text


def test_note_of_a_signal_that_is_not_asked_is_not_given():
    machine = signal(1, "fleet-src", "app_log", "error")
    user = signal(2, "other")

    prompt = build_urgent_prompt([machine, user], note_for)

    assert "FİLO İPUCU" not in prompt.text


def test_without_a_note_the_prompt_is_the_same_as_before():
    one = [signal(1, "other")]

    assert build_urgent_prompt(one, note_for).text == build_urgent_prompt(one).text
    assert build_prompt(one, CARDS, note_for).text == build_prompt(one, CARDS).text
