"""Index a local repository into a real Qdrant and use the MCP tools on it."""

import secrets
import string
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError

from mirrorbase.indexer import Indexer
from mirrorbase.server import ToolError, Tools, build_server

pytestmark = pytest.mark.qdrant

ISSUE = """import { renderIbanCertificatePdf } from './pdf'

export async function issueIbanCertificate(clientId: number) {
  const client = await loadClient(clientId)
  return renderIbanCertificatePdf(client)
}
"""

PREPARE = """export async function prepareIbanCertificate(clientId: number) {
  return issueIbanCertificate(clientId)
}
"""

TOPUP = """export function topUpWallet(walletId: string, amount: number) {
  return ledger.post(walletId, amount)
}
"""


def token() -> str:
    return "ghp_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))


def test_full_then_incremental_sync_and_tools(
    source_repo: Callable[..., Path], indexer_for: Callable[[Path], Indexer]
) -> None:
    leaked = token()
    source = source_repo(
        {
            "lib/issued-documents/issue.ts": ISSUE,
            "lib/issued-documents/prepare.ts": PREPARE,
            "lib/wallet/topup.ts": TOPUP,
            "lib/config.ts": f"export const githubToken = '{leaked}'\n",
            ".env": "SECRET=1\n",
            "package-lock.json": "{}\n",
        },
        "one",
    )
    indexer = indexer_for(source)
    [repo] = indexer.settings.repos()
    tools = Tools(indexer.settings, indexer)

    first = indexer.sync(repo)
    assert first.mode == "full"
    assert first.chunks_dropped_for_secrets == 1

    found = tools.search_code("iban certificate")["results"]
    paths = [r["path"] for r in found]
    assert paths[0] in ("lib/issued-documents/issue.ts", "lib/issued-documents/prepare.ts")
    assert "lib/wallet/topup.ts" not in paths[:2]
    assert found[0]["commit"] == first.commit

    assert all(leaked not in r["snippet"] for r in tools.search_code("github token")["results"])
    assert all(r["path"] != ".env" for r in tools.search_code("secret")["results"])

    symbol = tools.find_symbol("issueIbanCertificate")
    assert [d["path"] for d in symbol["definitions"]] == ["lib/issued-documents/issue.ts"]
    assert "lib/issued-documents/prepare.ts" in [r["path"] for r in symbol["references"]]

    read = tools.read_file("demo", "lib/config.ts")
    assert leaked not in read["text"]
    assert "redacted" in read["text"]
    with pytest.raises(ToolError):
        tools.read_file("demo", ".env")
    with pytest.raises(ToolError):
        tools.read_file("demo", "../etc/passwd")
    with pytest.raises(ToolError):
        tools.read_file("other", "lib/config.ts")

    listing = [e["path"] for e in tools.list_dir("demo", "")["entries"]]
    assert ".env" not in listing and "lib" in listing

    assert indexer.sync(repo).mode == "unchanged"

    source_repo(
        {
            "lib/wallet/topup.ts": None,
            "lib/wallet/refund.ts": "export function refundTopUp(id: string) { return id }\n",
        },
        "two",
    )
    second = indexer.sync(repo)
    assert second.mode == "incremental"
    assert second.files_indexed == 1 and second.files_removed == 1
    assert all(r["path"] != "lib/wallet/topup.ts" for r in tools.search_code("top up wallet")["results"])
    assert tools.search_code("refund")["results"][0]["path"] == "lib/wallet/refund.ts"
    assert tools.list_repos()["repos"][0]["commit"] == second.commit


def test_mcp_server_exposes_the_tools(source_repo: Callable[..., Path], indexer_for: Callable[[Path], Indexer]) -> None:
    source = source_repo({"lib/issued-documents/issue.ts": ISSUE}, "one")
    indexer = indexer_for(source)
    [repo] = indexer.settings.repos()
    indexer.sync(repo)
    server = build_server(indexer.settings, Tools(indexer.settings, indexer))

    async def run() -> None:
        names = {t.name for t in await server.list_tools()}
        assert names == {
            "search_code",
            "find_symbol",
            "trace_symbol",
            "find_writers",
            "find_api_link",
            "read_file",
            "list_dir",
            "list_repos",
        }
        result = await server.call_tool("search_code", {"query": "issueIbanCertificate"})
        assert not result.is_error
        assert "lib/issued-documents/issue.ts" in result.content[0].text  # type: ignore[union-attr]
        # In process the SDK raises; over the wire it becomes an is_error result.
        with pytest.raises(MCPToolError, match="unknown repo 'nope'"):
            await server.call_tool("read_file", {"repo": "nope", "path": "x"})

    anyio.run(run)


WEBHOOK = """export async function onEmailWebhook(event: Event) {
  if (event.type === 'email.bounced') {
    await prisma.notificationLog.update({
      where: { providerMessageId: event.id },
      data: { status: 'FAILED', errorMessage: 'email.bounced' },
    })
  }
}
"""

RETRY = """export async function retryFailedEmails() {
  const rows = await prisma.notificationLog.findMany({ where: { status: 'FAILED' } })
  for (const row of rows) await sendEmailTo(row)
}

export async function sendEmailTo(row: Row) {
  row.status = 'SENT'
  return deliver(row)
}
"""

ROUTE = """export async function GET() {
  return Response.json(await treasuryState())
}
"""

MOBILE = """export async function fetchTreasury() {
  const { data } = await client.GET('/api/admin/treasury')
  return data
}
"""


def test_trace_writers_and_api_links(source_repo: Callable[..., Path], indexer_for: Callable[[Path], Indexer]) -> None:
    source = source_repo(
        {
            "app/api/webhooks/email/route.ts": WEBHOOK,
            "lib/notifications/retry.ts": RETRY,
            "app/api/admin/treasury/route.ts": ROUTE,
            "mobile/lib/api/fetchers.ts": MOBILE,
        },
        "one",
    )
    indexer = indexer_for(source)
    [repo] = indexer.settings.repos()
    indexer.sync(repo)
    tools = Tools(indexer.settings, indexer)

    writers = tools.find_writers("status", "FAILED")
    assert [(w["path"], w["how"]) for w in writers["writes"]] == [("app/api/webhooks/email/route.ts", "object")]
    assert [r["path"] for r in writers["filters_and_reads"]] == ["lib/notifications/retry.ts"]
    assert {w["path"] for w in tools.find_writers("status")["writes"]} == {
        "app/api/webhooks/email/route.ts",
        "lib/notifications/retry.ts",
    }

    trace = tools.trace_symbol("sendEmailTo")
    assert [d["path"] for d in trace["definitions"]] == ["lib/notifications/retry.ts"]
    assert [(c["symbol"], c["call_line"]) for c in trace["callers"]] == [("retryFailedEmails", 3)]
    assert "deliver" not in {c["symbol"] for c in trace["callees"]}

    link = tools.find_api_link("/api/admin/treasury")
    assert [(h["repo"], h["path"], h["method"]) for h in link["handlers"]] == [
        ("demo", "app/api/admin/treasury/route.ts", "GET")
    ]
    assert [(c["path"], c["line"]) for c in link["callers"]] == [("mobile/lib/api/fetchers.ts", 2)]
    assert tools.find_api_link("/api/treasury/state")["suggestions"] == ["/api/admin/treasury"]

    search = tools.search_code("email bounced failed", limit=1)
    assert search["also_in"]
