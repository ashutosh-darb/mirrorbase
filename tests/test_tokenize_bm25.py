from mirrorbase import bm25
from mirrorbase.tokenize import identifiers, split_word, tokenize


def test_split_word_handles_code_naming() -> None:
    assert split_word("issueIbanCertificate") == ["issue", "iban", "certificate"]
    assert split_word("parseHTTPResponse2") == ["parse", "http", "response", "2"]
    assert split_word("UNIFIED_NATIONAL_NUMBER") == ["unified", "national", "number"]
    assert split_word("render_v21") == ["render", "v", "21"]


def test_tokenize_keeps_whole_identifiers_and_their_words() -> None:
    tokens = tokenize("export async function issueIbanCertificate(clientId) {}")
    assert "issueibancertificate" in tokens
    assert {"issue", "iban", "certificate", "client", "id", "clientid"} <= set(tokens)


def test_tokenize_splits_paths_and_kebab_case() -> None:
    tokens = tokenize("lib/issued-documents/issue.ts")
    assert {"lib", "issued", "documents", "issue", "ts"} <= set(tokens)


def test_tokenize_keeps_arabic_words() -> None:
    assert "شهادة" in tokenize("// شهادة الايبان")


def test_identifiers_are_distinct_and_case_kept() -> None:
    assert identifiers("foo(bar); foo(Baz); x") == ["foo", "bar", "Baz"]


def test_document_vector_grows_with_term_frequency_and_saturates() -> None:
    _, once = bm25.document_vector(["iban"], 10)
    _, twice = bm25.document_vector(["iban", "iban"], 10)
    _, many = bm25.document_vector(["iban"] * 50, 10)
    assert once[0] < twice[0] < many[0] < bm25.K1 + 1


def test_document_vector_has_unique_sorted_indices() -> None:
    indices, values = bm25.document_vector(["a1", "b2", "a1", "c3"], 4)
    assert indices == sorted(set(indices))
    assert len(indices) == len(values) == 3


def test_query_vector_is_unit_weight_per_distinct_token() -> None:
    indices, values = bm25.query_vector(["iban", "iban", "certificate"])
    assert len(indices) == 2
    assert values == [1.0, 1.0]
