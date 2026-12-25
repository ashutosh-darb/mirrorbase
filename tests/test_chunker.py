from mirrorbase.chunker import MAX_LINES, chunk_file

TS = """import { db } from './db'
import { pdf } from './pdf'
import { log } from './log'

export async function issueIbanCertificate(clientId: number) {
  return pdf(await db.client(clientId))
}

export const prepareIbanCertificate = async (clientId: number) => {
  return null
}

interface Certificate { id: string }

type Layout = 'V2.1' | 'legacy'

class Renderer {
  render() { return 1 }
}
"""


def test_typescript_declarations_become_named_chunks() -> None:
    chunks = chunk_file("lib/issued-documents/issue.ts", TS)
    by_symbol = {c.symbol: c for c in chunks if c.symbol}
    assert by_symbol["issueIbanCertificate"].kind == "function"
    assert by_symbol["issueIbanCertificate"].start_line == 5
    assert by_symbol["issueIbanCertificate"].end_line == 7
    assert by_symbol["prepareIbanCertificate"].kind == "function"
    assert by_symbol["Certificate"].kind == "interface"
    assert by_symbol["Layout"].kind == "type"
    assert by_symbol["Renderer"].kind == "class"
    imports = [c for c in chunks if c.kind == "block"]
    assert imports and imports[0].start_line == 1
    assert "issueIbanCertificate" in by_symbol["issueIbanCertificate"].identifiers


def test_tsx_component() -> None:
    chunks = chunk_file("app/page.tsx", "export default function Page() {\n  return <div>Hi</div>\n}\n")
    assert [(c.symbol, c.kind) for c in chunks] == [("Page", "function")]


def test_big_class_is_split_into_members() -> None:
    methods = "\n".join(f"  method{i}() {{\n    return {i}\n  }}" for i in range(60))
    chunks = chunk_file("big.ts", f"export class Big {{\n{methods}\n}}\n")
    symbols = [c.symbol for c in chunks]
    assert "Big" in symbols
    assert "Big.method0" in symbols and "Big.method59" in symbols
    assert all(c.end_line - c.start_line + 1 <= MAX_LINES for c in chunks)


def test_java_class_and_methods() -> None:
    body = "\n".join(f"    public void post{i}(int a) {{\n        a++;\n    }}" for i in range(50))
    src = f"package ledger;\n\nimport java.util.List;\n\npublic class LedgerService {{\n{body}\n}}\n"
    chunks = chunk_file("src/main/java/LedgerService.java", src)
    symbols = {c.symbol for c in chunks}
    assert "LedgerService" in symbols
    assert "LedgerService.post0" in symbols


def test_markdown_is_split_by_heading() -> None:
    md = "# Guide\nintro\n\n## Top-ups\ntext\n```\n# not a heading\n```\n## Refunds\nmore\n"
    chunks = chunk_file("docs/guide.md", md)
    assert [c.symbol for c in chunks] == ["Guide", "Top-ups", "Refunds"]


def test_prisma_models() -> None:
    src = (
        'generator client {\n  provider = "prisma-client-js"\n}\n\n'
        "model IssuedDocument {\n  id String @id\n  unifiedNumber String\n}\n"
    )
    chunks = chunk_file("prisma/schema.prisma", src)
    assert ("IssuedDocument", "model") in [(c.symbol, c.kind) for c in chunks]


def test_unknown_text_is_cut_into_windows() -> None:
    chunks = chunk_file("data.txt", "\n".join(f"line {i}" for i in range(300)))
    assert len(chunks) > 1
    assert chunks[0].start_line == 1 and chunks[-1].end_line == 300
