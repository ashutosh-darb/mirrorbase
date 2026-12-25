"""Hybrid search with the real self-hosted model. Needs Qdrant and MIRRORBASE_TEST_DENSE=1
(the model, ~0.6 GB, is downloaded once into the fastembed cache)."""

import os
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from mirrorbase.cli import migrate_dense
from mirrorbase.config import Settings
from mirrorbase.dense import Embedder
from mirrorbase.indexer import Indexer
from mirrorbase.server import Tools
from mirrorbase.state import StateFile
from mirrorbase.store import Store

pytestmark = [
    pytest.mark.qdrant,
    pytest.mark.skipif(os.environ.get("MIRRORBASE_TEST_DENSE") != "1", reason="set MIRRORBASE_TEST_DENSE=1"),
]

FREEZE = """export async function setCardFrozen(cardId: string, frozen: boolean) {
  // Temporarily blocks all spending on the card until it is unfrozen.
  return prisma.card.update({ where: { id: cardId }, data: { status: frozen ? 'FROZEN' : 'ACTIVE' } })
}
"""

TOPUP = """export async function topUpWallet(walletId: string, amount: number) {
  return ledger.credit(walletId, amount)
}
"""


@pytest.fixture
def embedder() -> Embedder:
    return Embedder("jinaai/jina-embeddings-v2-base-code")


@pytest.fixture
def dense_indexer(tmp_path: Path, qdrant_url: str, embedder: Embedder) -> Iterator[Callable[[Path, bool], Indexer]]:
    stores: list[Store] = []

    def make(source: Path, dense: bool) -> Indexer:
        repos_file = tmp_path / "repos.yaml"
        repos_file.write_text(f"repos:\n  - name: demo\n    url: file://{source}\n    branch: main\n")
        prefix = f"test_{uuid.uuid4().hex[:8]}_"
        settings = Settings(
            repos_file=repos_file, data_dir=tmp_path / "data", qdrant_url=qdrant_url, collection_prefix=prefix
        )
        store = Store(qdrant_url, prefix, dense_dimensions=embedder.dimensions if dense else None)
        stores.append(store)
        return Indexer(settings, store, StateFile(settings.data_dir / "state.json"), embedder if dense else None)

    yield make
    for store in stores:
        store.drop()


def test_hybrid_finds_code_by_meaning(
    source_repo: Callable[..., Path], dense_indexer: Callable[[Path, bool], Indexer]
) -> None:
    source = source_repo({"lib/cards/freeze.ts": FREEZE, "lib/wallet/topup.ts": TOPUP}, "one")
    indexer = dense_indexer(source, True)
    [repo] = indexer.settings.repos()
    indexer.sync(repo)
    assert indexer.store.live_has_dense()
    results = Tools(indexer.settings, indexer).search_code("how do we stop a card from spending temporarily")["results"]
    assert results[0]["path"] == "lib/cards/freeze.ts"


def test_migrate_dense_copies_and_switches(
    source_repo: Callable[..., Path], dense_indexer: Callable[[Path, bool], Indexer], embedder: Embedder
) -> None:
    source = source_repo({"lib/cards/freeze.ts": FREEZE, "lib/wallet/topup.ts": TOPUP}, "one")
    sparse = dense_indexer(source, False)
    [repo] = sparse.settings.repos()
    sparse.sync(repo)
    before = sparse.store.count()
    upgraded = Indexer(
        sparse.settings,
        Store(sparse.settings.qdrant_url, sparse.settings.collection_prefix, dense_dimensions=embedder.dimensions),
        sparse.state,
        embedder,
    )
    migrate_dense(upgraded)
    assert upgraded.store.live_collection().endswith("code_v2")
    assert upgraded.store.count() == before
    assert upgraded.store.live_has_dense()
    assert Tools(upgraded.settings, upgraded).search_code("freeze card")["results"][0]["path"] == "lib/cards/freeze.ts"
