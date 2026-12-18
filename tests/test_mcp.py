import json
import sys
import threading
from pathlib import Path

import anyio
import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from test_endpoints import CASES

from cnpjaberto import Client, __version__
from cnpjaberto.mcp import TOOLS, build_server


async def test_tool_discovery_and_schemas(sdk):
    server = build_server(client=sdk)
    tools = {t.name: t for t in await server.list_tools()}
    assert set(tools) == set(TOOLS) | {"search_companies"}
    assert len(tools) == 58
    assert set(TOOLS.values()) | {"search"} == {case[0] for case in CASES}
    for tool in tools.values():
        assert tool.description
        assert tool.outputSchema, tool.name
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert "self" not in tool.inputSchema["properties"]
        assert "kwargs" not in tool.inputSchema["properties"]
    assert tools["search_companies"].inputSchema["required"] == ["query"]
    assert "exclude" in tools["companies_by_contact"].inputSchema["properties"]
    assert "q" in tools["list_filiais"].inputSchema["properties"]
    assert tools["leads"].inputSchema["required"] == ["uf"]
    assert (
        tools["common_owners"].inputSchema["properties"]["cnpjs"]["items"]["type"]
        == "string"
    )
    assert "PRO" in tools["compliance_dossier"].description
    assert tools["panorama_alphanumeric"].inputSchema["required"] == ["year"]
    assert tools["owner_companies_summary"].inputSchema["required"] == ["name"]
    assert "rede_social" in tools["leads"].inputSchema["properties"]


@pytest.mark.parametrize("method,kwargs,path,payload", CASES, ids=[c[0] for c in CASES])
async def test_every_tool_dispatches_with_valid_output(
    sdk, httpx_mock, method, kwargs, path, payload
):
    if isinstance(payload, str):
        httpx_mock.add_response(text=payload)
    else:
        httpx_mock.add_response(json=payload)
    name = next(
        (name for name, target in TOOLS.items() if target == method), "search_companies"
    )
    if method == "search":
        kwargs = {"query": kwargs["q"]}
    if method == "owner_summary":
        kwargs = {"name": kwargs["nome"]}
    if method == "panorama_alphanumeric":
        kwargs = {"year": kwargs["ano"]}
    result = await build_server(client=sdk).call_tool(name, kwargs)
    assert result
    assert httpx_mock.get_request().url.path == path


async def test_protocol_error_result_and_guide(sdk, httpx_mock):
    httpx_mock.add_response(
        status_code=403,
        json={"detail": {"error": "Exclusivo Pro", "upgrade_url": "/planos"}},
    )
    server = build_server(client=sdk)
    async with create_connected_server_and_client_session(
        server._mcp_server
    ) as session:
        listed = await session.list_tools()
        assert len(listed.tools) == 58
        result = await session.call_tool(
            "compliance_dossier", {"cnpj": "18236120000158"}
        )
        assert result.isError
        assert "Exclusivo Pro" in result.content[0].text
        assert "/planos" in result.content[0].text
        guide = await session.read_resource("cnpjaberto://guide")
        assert "contact_gated" in guide.contents[0].text


async def test_mcp_rate_limit_and_invalid_input(sdk, httpx_mock):
    server = build_server(client=sdk)
    httpx_mock.add_response(
        status_code=429, json={"detail": "Cota mensal"}, headers={"Retry-After": "60"}
    )
    with pytest.raises(ToolError, match="Retry-After: 60"):
        await server.call_tool("lookup_cnpj", {"cnpj": "18236120000158"})
    with pytest.raises(ToolError, match="4 caracteres"):
        await server.call_tool("search_companies", {"query": "abc"})
    assert len(httpx_mock.get_requests()) == 1


async def test_client_lifecycle(monkeypatch):
    sdk = Client("key")
    monkeypatch.setattr("cnpjaberto.mcp.Client", lambda **kwargs: sdk)
    server = build_server()
    async with create_connected_server_and_client_session(
        server._mcp_server
    ) as session:
        await session.list_tools()
        assert not sdk._http.is_closed
    assert sdk._http.is_closed


async def test_borrowed_sdk_not_closed(sdk):
    server = build_server(client=sdk)
    async with create_connected_server_and_client_session(
        server._mcp_server
    ) as session:
        await session.list_tools()
    assert not sdk._http.is_closed


@pytest.mark.parametrize("console_script", [False, True])
async def test_stdio_handshake(console_script):
    # Exercises the installed module entrypoint and real JSON-RPC framing,
    # without network calls or a real credential.
    params = StdioServerParameters(
        command=str(Path(sys.executable).with_name("cnpjaberto-mcp"))
        if console_script
        else sys.executable,
        args=[] if console_script else ["-m", "cnpjaberto.mcp"],
        env={"CNPJABERTO_API_KEY": "test-key"},
    )
    with anyio.fail_after(20):
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                initialized = await session.initialize()
                assert initialized.serverInfo.name == "cnpjaberto"
                assert initialized.serverInfo.version == __version__
                assert len((await session.list_tools()).tools) == 58


async def test_http_work_does_not_block_protocol_thread():
    protocol_thread = threading.get_ident()

    def handler(request):
        assert threading.get_ident() != protocol_thread
        return httpx.Response(200, json={"results": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        sdk = Client("key", client=http)
        result = await build_server(client=sdk).call_tool(
            "search_companies", {"query": "banco"}
        )
        assert result


async def test_social_replies_list_profiles_per_company_and_keep_json(sdk, httpx_mock):
    company = {
        "cnpj": "00000000000191",
        "company_name": "Exemplo",
        "social_links": [
            {
                "network": "instagram",
                "label": "Instagram",
                "url": "https://instagram.com/exemplo.br",
            },
            {
                "network": "facebook",
                "label": "Facebook",
                "url": "https://facebook.com/exemplo",
            },
            {
                "network": "facebook",
                "label": "Facebook",
                "url": "https://facebook.com/profile.php?id=123",
            },
        ],
        "social_evidence": [{"association": "unknown", "reachability": "not_verified"}],
    }
    expected = "\n".join(
        [
            "Exemplo · 00000000000191",
            "Instagram @exemplo.br — https://instagram.com/exemplo.br",
            "Facebook — https://facebook.com/exemplo",
            "Facebook — https://facebook.com/profile.php?id=123",
        ]
    )
    rows = [
        {**company, "enrichment_status": "available"},
        {
            "cnpj": "47960950000121",
            "social_links": [],
            "enrichment_status": "not_enriched",
        },
        {
            "cnpj": "33000167000101",
            "social_links": [],
            "enrichment_status": "not_found",
        },
    ]
    empty = {
        "social_links": [],
        "social_contact_status": "missing",
        "social_evidence": [],
    }
    search = {"results": [{"cnpj": "00.000.000/0001-91", "razao_social": "Exemplo"}]}
    for data in (search, company, {"results": rows}, empty):
        httpx_mock.add_response(json=data)
    server = build_server(client=sdk)
    async with create_connected_server_and_client_session(
        server._mcp_server
    ) as session:
        match = await session.call_tool("search_companies", {"query": "Exemplo"})
        assert match.structuredContent == search
        cnpj = match.structuredContent["results"][0]["cnpj"]
        single = await session.call_tool("company_social_links", {"cnpj": cnpj})
        assert (
            httpx_mock.get_requests()[1].url.path
            == "/api/cnpj/00000000000191/presenca-digital"
        )
        batch = await session.call_tool(
            "company_social_links_batch", {"cnpjs": [row["cnpj"] for row in rows]}
        )
        missing = await session.call_tool(
            "company_social_links", {"cnpj": company["cnpj"]}
        )
        assert single.content[0].text == expected
        assert batch.content[0].text == "\n\n".join(
            [
                expected,
                "47960950000121\nDados de redes sociais ainda não coletados.",
                "33000167000101\nCNPJ não encontrado.",
            ]
        )
        assert missing.content[0].text == "Nenhum perfil cadastrado para este CNPJ."
        for result, data in [
            (single, company),
            (batch, {"results": rows}),
            (missing, empty),
        ]:
            assert result.structuredContent == data
            assert result.content[1].annotations.audience == ["assistant"]
            assert json.loads(result.content[1].text) == data


async def test_social_links_and_catalog_through_protocol(sdk, httpx_mock):
    payload = {
        "social_links": [{"network": "x", "url": "https://x.com/example"}],
        "social_evidence": [{"reachability": "not_verified", "association": "unknown"}],
    }
    httpx_mock.add_response(json=payload)
    httpx_mock.add_response(
        json={
            "items": [
                {"denominacao": "Alpha"},
                {"denominacao": "Beta"},
                {"denominacao": "ALPHA 2"},
            ]
        }
    )
    server = build_server(client=sdk)
    async with create_connected_server_and_client_session(
        server._mcp_server
    ) as session:
        result = await session.call_tool(
            "company_social_links", {"cnpj": "12.abc.345/01de-35"}
        )
        assert not result.isError
        assert result.structuredContent == payload
        result = await session.call_tool(
            "fund_catalog", {"tipo": "fii", "q": "alpha", "page": 2, "per_page": 1}
        )
        assert not result.isError
        assert result.structuredContent == {
            "items": [{"denominacao": "ALPHA 2"}],
            "page": 2,
            "per_page": 1,
            "total": 2,
        }
    first, second = httpx_mock.get_requests()
    assert first.url.path == "/api/cnpj/12ABC34501DE35/presenca-digital"
    assert dict(second.url.params) == {"situacao": "Em Funcionamento Normal"}


@pytest.mark.parametrize(
    "name,kwargs,path",
    [
        ("owner_summary", {"nome": "Maria"}, "/api/socio/empresas-resumo"),
        (
            "business_group",
            {"cnpj": "00000000000191"},
            "/api/intelligence/grupo/00000000000191",
        ),
        ("panorama_alphanumeric", {"ano": 2025}, "/api/panorama/alfanumericos/2025"),
    ],
)
async def test_legacy_tools(sdk, httpx_mock, name, kwargs, path):
    httpx_mock.add_response(json={"result": "ok"})
    server = build_server(client=sdk)
    async with create_connected_server_and_client_session(
        server._mcp_server
    ) as session:
        result = await session.call_tool(name, kwargs)
        assert not result.isError
    assert httpx_mock.get_request().url.path == path


async def test_redact_key_from_reflected_error(sdk, httpx_mock):
    httpx_mock.add_response(status_code=403, json={"detail": "Access denied test-key"})
    with pytest.raises(ToolError) as caught:
        await build_server(client=sdk).call_tool(
            "company_social_links_batch", {"cnpjs": ["00000000000191"]}
        )
    assert "test-key" not in str(caught.value)
    assert "403" in str(caught.value)
