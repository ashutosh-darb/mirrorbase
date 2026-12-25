from pathlib import Path

from mirrorbase.links import LinkIndex, extract, normalize


def test_normalize_matches_every_parameter_style() -> None:
    expected = "/api/cards/{}/freeze"
    for route in (
        "/api/cards/[cardId]/freeze",
        "/api/cards/${id}/freeze/",
        "/api/cards/{id}/freeze",
        "/api/cards/:id/freeze",
    ):
        assert normalize(route) == expected
    assert normalize("/api/status?verificationId=1") == "/api/status"


def test_next_route_handler() -> None:
    text = "export async function GET(req) {}\nexport const POST = handler\n"
    links = extract("darb-portal", "app/api/admin/(treasury)/treasury/[id]/route.ts", text)
    assert {(link.role, link.route, link.method) for link in links} == {
        ("serves", "/api/admin/treasury/{}", "GET"),
        ("serves", "/api/admin/treasury/{}", "POST"),
    }


def test_spring_controller_combines_class_and_method_paths() -> None:
    text = """@RestController
@RequestMapping("/api/accounts")
public class AccountController {
    @GetMapping("/{id}")
    public X get() {}
    @RequestMapping(value = "/sync", method = RequestMethod.PUT)
    public X sync() {}
}
"""
    links = extract("darb-ledger", "src/main/java/AccountController.java", text)
    assert {(link.role, link.route, link.method, link.line) for link in links} == {
        ("serves", "/api/accounts/{}", "GET", 4),
        ("serves", "/api/accounts/sync", "PUT", 6),
    }


def test_calls_in_literals_and_templates() -> None:
    text = """const { data } = await client.GET('/api/admin/treasury');
await trackedFetch('Ledger', `${this.baseURL}/api/accounts/${encodeURIComponent(id)}`, { method: 'POST' })
fetch(`/api/device-verification/status?verificationId=${v}`)
"""
    links = extract("darb-mobile", "lib/api/fetchers.ts", text)
    assert [(link.route, link.method, link.line) for link in links] == [
        ("/api/admin/treasury", "GET", 1),
        ("/api/accounts/{}", "POST", 2),
        ("/api/device-verification/status", None, 3),
    ]


def test_index_finds_handlers_and_callers_across_repos(tmp_path: Path) -> None:
    index = LinkIndex(tmp_path / "links.json")
    index.update(
        "darb-portal",
        {
            "app/api/admin/treasury/route.ts": extract(
                "darb-portal", "app/api/admin/treasury/route.ts", "export function GET() {}"
            )
        },
        [],
        replace_all=True,
    )
    index.update(
        "darb-mobile",
        {"lib/api/fetchers.ts": extract("darb-mobile", "lib/api/fetchers.ts", "client.GET('/api/admin/treasury')")},
        [],
        replace_all=True,
    )
    found = index.find("/api/admin/treasury")
    assert [(link.repo, link.role) for link in found["serves"]] == [("darb-portal", "serves")]
    assert [(link.repo, link.role) for link in found["calls"]] == [("darb-mobile", "calls")]
    assert index.find("/api/admin/treasury", "POST")["serves"] == []
    assert index.suggest("/api/treasury/state") == ["/api/admin/treasury"]

    index.update("darb-mobile", {}, ["lib/api/fetchers.ts"], replace_all=False)
    assert index.find("/api/admin/treasury")["calls"] == []
