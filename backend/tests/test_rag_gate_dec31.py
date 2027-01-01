"""L2 RAG gate (2026-12-31): score below the bar -> UNVERIFIED, not a guess.

`knowledge_injector` matched approved knowledge by keyword only: no score,
so a question with no real support still got a "grounded" prompt. The gate
ranks the APPROVED knowledge sections against the question, and anything
under the bar is UNVERIFIED and is said so at the service, not left to the
model. The scorer is lexical (BM25); a semantic/embedding scorer plugs in
through `Scorer` and is NOT built (needs a provider + cost GO).
"""
from __future__ import annotations

import importlib

import pytest

# (question, expected chunk heading or None = must be UNVERIFIED)
FIXTURE = [
    ("Does ORA push straight to my live branch?", "How a fix ships"),
    ("How does a fix get shipped to my repo?", "How a fix ships"),
    ("What is Loop Mode and what does it verify?", "Modes"),
    ("Which mode is the default fast single task one?", "Modes"),
    ("What is Vanguard?", "Vanguard"),
    ("What does the security scan layer check for?", "Vanguard"),
    ("What is the refund policy?", None),
    ("Who is the CEO of the company?", None),
    ("What is the server uptime guarantee percentage?", None),
    ("Which database vendor hosts my data?", None),
]


def _g():
    return importlib.import_module("services.rag_gate")


class TestScoring:
    def test_empty_inputs_score_nothing(self):
        g = _g()
        assert g.rank("", [{"id": "a", "text": "hello"}]) == []
        assert g.rank("hello", []) == []
        assert g.rank(None, [{"id": "a", "text": "hello"}]) == []
        assert g.rank("hello", None) == []

    def test_ranks_the_matching_chunk_first(self):
        g = _g()
        docs = [{"id": "a", "text": "cats purr softly at night"},
                {"id": "b", "text": "vanguard scans code for injection"}]
        out = g.rank("what does vanguard scan", docs)
        assert out[0]["id"] == "b"

    def test_unicode_and_duplicates_do_not_crash(self):
        g = _g()
        docs = [{"id": "a", "text": "ਸਾਈਨਅਪ ਸਾਈਨਅਪ ਸਾਈਨਅਪ"}, {"id": "a", "text": "x"}]
        assert isinstance(g.rank("ਸਾਈਨਅਪ", docs), list)

    def test_huge_query_is_bounded(self):
        g = _g()
        docs = [{"id": "a", "text": "word " * 10}]
        assert isinstance(g.rank("word " * 200_000, docs), list)

    def test_non_dict_and_bad_docs_are_skipped(self):
        g = _g()
        docs = [None, 5, {"id": 1}, {"text": "t"}, {"id": "ok", "text": "alpha beta"}]
        out = g.rank("alpha", docs)
        assert [d["id"] for d in out] == ["ok"]


class TestJudge:
    def test_no_hits_is_unverified(self):
        v = _g().judge("anything", [])
        assert v["verdict"] == "UNVERIFIED" and v["top_score"] == 0.0

    def test_score_below_bar_is_unverified(self):
        v = _g().judge("q", [{"id": "a", "score": 0.1}], min_score=0.5)
        assert v["verdict"] == "UNVERIFIED" and v["hits"] == []

    def test_score_at_or_above_bar_is_grounded(self):
        v = _g().judge("q", [{"id": "a", "score": 0.5}, {"id": "b", "score": 0.9}],
                       min_score=0.5)
        assert v["verdict"] == "GROUNDED"
        assert [h["id"] for h in v["hits"]] == ["b", "a"]

    @pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), -1, "x", True])
    def test_bad_score_values_never_ground_an_answer(self, bad):
        v = _g().judge("q", [{"id": "a", "score": bad}], min_score=0.2)
        assert v["verdict"] == "UNVERIFIED"

    @pytest.mark.parametrize("bar", [None, float("nan"), -5, "x", 0])
    def test_bad_bar_falls_back_to_default_not_zero(self, bar):
        v = _g().judge("q", [{"id": "a", "score": 0.0001}], min_score=bar)
        assert v["verdict"] == "UNVERIFIED"

    def test_result_has_no_raw_query_echo(self):
        v = _g().judge("SECRET-QUERY-TEXT", [])
        assert "SECRET-QUERY-TEXT" not in repr(v)


class TestCorpus:
    def test_only_approved_files_are_in_the_corpus(self):
        ids = {c["id"] for c in _g().load_corpus()}
        assert ids, "no approved knowledge sections loaded"
        assert not any(i.startswith(("pricing.md", "security-checks.md",
                                     "marketing-style.md")) for i in ids)

    def test_chunks_carry_file_and_heading(self):
        for c in _g().load_corpus():
            assert "::" in c["id"] and c["text"].strip()


class TestFixtureTenQuestions:
    def _decide(self, q):
        g = _g()
        return g.judge(q, g.rank(q, g.load_corpus()))

    # MEASURED, not tuned to 10/10: lexical scoring misses paraphrases.
    KNOWN_MISSES = frozenset({
        "Does ORA push straight to my live branch?",      # false UNVERIFIED (0.34)
        "How does a fix get shipped to my repo?",          # false UNVERIFIED (0.16)
        "What is Vanguard?",                               # grounded, but top chunk is the intro that also names it
    })

    def test_fixture_hit_rate_is_7_of_10_and_misses_are_the_known_ones(self):
        wrong = set()
        for q, want in FIXTURE:
            v = self._decide(q)
            if want is None:
                ok = v["verdict"] == "UNVERIFIED"
            else:
                ok = (v["verdict"] == "GROUNDED"
                      and v["hits"][0]["id"].endswith("::" + want))
            if not ok:
                wrong.add(q)
        assert len(FIXTURE) - len(wrong) == 7, sorted(wrong)
        assert wrong == self.KNOWN_MISSES

    def test_no_miss_is_a_false_grounding_on_unsupported_text(self):
        """Safety property: every miss fails toward UNVERIFIED or toward a
        chunk that really mentions the topic, never a grounded answer to an
        out-of-corpus question."""
        for q, want in FIXTURE:
            if want is None:
                assert self._decide(q)["verdict"] == "UNVERIFIED", q

    def test_out_of_corpus_never_grounded_4_of_4(self):
        unver = [q for q, w in FIXTURE if w is None
                 and self._decide(q)["verdict"] == "UNVERIFIED"]
        assert len(unver) == 4


class TestWiringIntoAnswerContext:
    async def test_unverified_question_gets_an_explicit_unverified_block(self, monkeypatch):
        monkeypatch.setenv("ORA_KNOWLEDGE_MODE", "on")
        from services import knowledge_injector as ki
        block, _files = await ki.build_answer_context(None, None, "What is the refund policy?")
        assert "UNVERIFIED" in block

    async def test_grounded_question_is_not_marked_unverified(self, monkeypatch):
        monkeypatch.setenv("ORA_KNOWLEDGE_MODE", "on")
        from services import knowledge_injector as ki
        block, _f = await ki.build_answer_context(
            None, None, "Does ORA push directly to my live branch? how does a fix ship")
        assert "UNVERIFIED" not in block

    async def test_mode_off_is_byte_identical_empty(self, monkeypatch):
        monkeypatch.delenv("ORA_KNOWLEDGE_MODE", raising=False)
        from services import knowledge_injector as ki
        assert await ki.build_answer_context(None, None, "What is the refund policy?") == ("", [])

    async def test_shadow_mode_never_changes_the_block(self, monkeypatch):
        monkeypatch.setenv("ORA_KNOWLEDGE_MODE", "shadow")
        from services import knowledge_injector as ki
        block, _f = await ki.build_answer_context(None, None, "What is the refund policy?")
        assert block == ""
