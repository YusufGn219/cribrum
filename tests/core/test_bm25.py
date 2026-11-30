"""Bölücü ve BM25 dizini."""

import unicodedata

import pytest

from cribrum.core.bm25 import BM25Index, tokenize


def test_tokens_are_folded_the_turkish_way():
    assert tokenize("İADE Işık ödeme ÇŞĞÜÖ") == ["iade", "isik", "odeme", "csguo"]


def test_apostrophe_suffix_is_dropped():
    assert tokenize("API'de PDF’ini") == ["api", "pdf"]


def test_identifiers_yield_whole_and_parts():
    assert tokenize("createDraft") == ["createdraft", "create", "draft"]
    assert tokenize("client_ip HTTPServer") == [
        "client_ip",
        "client",
        "ip",
        "httpserver",
        "http",
        "server",
    ]


def test_single_characters_and_punctuation_are_ignored():
    assert tokenize("a 1 - !! __ ve") == ["ve"]
    assert tokenize("") == []


def test_decomposed_letters_do_not_split_words():
    assert tokenize(unicodedata.normalize("NFD", "ödeme geçişi")) == ["odeme", "gecisi"]


def test_prefix_length_matches_inflected_forms():
    assert tokenize("ödemelerde ödeme SMS", 5) == ["odeme", "odeme", "sms"]
    assert tokenize("ödemelerde") != tokenize("ödeme")


def test_rare_word_ranks_higher_and_no_match_is_empty():
    index = BM25Index([["ortak", "nadir"], ["ortak", "diger"], ["ortak", "baska"]])

    assert [doc for doc, _ in index.search(["ortak", "nadir"])] == [0, 1, 2]
    assert index.search(["yok"]) == []
    assert index.search([]) == []


def test_ties_keep_document_order_and_k_limits():
    index = BM25Index([["x"], ["x"], ["x"], ["x"]])

    assert [doc for doc, _ in index.search(["x"], k=3)] == [0, 1, 2]


def test_repeated_query_word_counts_once():
    index = BM25Index([["x", "y"], ["z"]])

    assert index.scores(["x", "x", "x"]) == index.scores(["x"])


def test_score_matches_the_formula():
    # n=2, df=1: idf = ln(2); iki belge de ortalama boyda ve tf=1: terim puanı idf'e eşit.
    index = BM25Index([["x", "y"], ["z", "w"]])

    assert index.scores(["x"]) == [pytest.approx(0.6931, abs=1e-4), 0.0]


@pytest.mark.parametrize("docs", [[], [[]], [[], []]])
def test_empty_corpus_does_not_fail(docs):
    assert BM25Index(docs).search(["x"]) == []
