import json

import httpx
import pytest

from src.services.nexus.client import NexusApiError
from src.services.nexus.graphql_client import NexusGraphQLClient

GQL_URL = "https://api.nexusmods.com/v2/graphql"


@pytest.fixture
async def client():
    c = NexusGraphQLClient("test-key", version="1.0.0-test")
    yield c
    await c.aclose()


def _node(**overrides):
    base = {
        "id": "x1",
        "modId": 12604,
        "uid": 7318624307553,
        "name": "SkyUI",
        "author": "SkyUI Team",
        "pictureUrl": "https://example.com/main.png",
        "thumbnailUrl": "https://example.com/thumb.png",
        "thumbnailLargeUrl": "",
        "downloads": 27183669,
        "endorsements": 513087,
        "adult": False,
        "createdAt": "2017-10-01T11:55:43Z",
        "updatedAt": "2026-12-06T13:45:35Z",
        "gameId": 1704,
        "version": "6.12",
        "summary": "summary",
        "description": "[b]d[/b]",
        "status": "published",
    }
    base.update(overrides)
    return base


def _request_json(route) -> dict:
    return json.loads(route.calls.last.request.content.decode())


def test_empty_key_is_rejected():
    with pytest.raises(NexusApiError):
        NexusGraphQLClient("")


async def test_list_mods_maps_nodes_and_pagination(client, respx_mock):
    route = respx_mock.post(GQL_URL).mock(
        return_value=httpx.Response(
            200,
            json={"data": {"mods": {"nodes": [_node()], "nodesCount": 1, "totalCount": 150078}}},
        )
    )
    records, total = await client.list_mods("skyrimspecialedition", sort="downloads", offset=0, count=40)
    assert total == 150078
    assert len(records) == 1
    rec = records[0]
    assert rec.mod_id == 12604
    assert rec.uid == 7318624307553
    assert rec.name == "SkyUI"
    assert rec.picture_url == "https://example.com/main.png"
    assert rec.mod_downloads == 27183669
    assert rec.endorsement_count == 513087
    assert rec.domain_name == "skyrimspecialedition"
    assert rec.game_id == 1704
    assert rec.created_timestamp == 1506858943  # 2017-10-01T11:55:43Z
    assert rec.contains_adult_content is False
    req = _request_json(route)["variables"]
    assert req["filter"] == {"gameDomainName": [{"value": "skyrimspecialedition", "op": "EQUALS"}]}
    assert req["sort"] == [{"downloads": {"direction": "DESC"}}]
    assert req["offset"] == 0 and req["count"] == 40


async def test_list_mods_category_filter_and_name_mapping(client, respx_mock):
    route = respx_mock.post(GQL_URL).mock(
        return_value=httpx.Response(
            200,
            json={"data": {"mods": {"nodes": [_node(category="Gameplay")], "nodesCount": 1, "totalCount": 42}}},
        )
    )
    records, total = await client.list_mods("skyrimspecialedition", category="Gameplay")
    assert total == 42
    assert records[0].category_name == "Gameplay"
    req = _request_json(route)["variables"]
    assert req["filter"]["categoryName"] == [{"value": "Gameplay", "op": "EQUALS"}]
    assert req["filter"]["gameDomainName"] == [{"value": "skyrimspecialedition", "op": "EQUALS"}]


async def test_list_mods_search_uses_name_stemmed_and_relevance(client, respx_mock):
    route = respx_mock.post(GQL_URL).mock(
        return_value=httpx.Response(200, json={"data": {"mods": {"nodes": [], "nodesCount": 0, "totalCount": 0}}})
    )
    records, total = await client.list_mods("skyrimspecialedition", query="SkyUI")
    assert records == [] and total == 0
    req = _request_json(route)["variables"]
    assert req["filter"]["nameStemmed"] == [{"value": "SkyUI", "op": "MATCHES"}]
    assert req["sort"] == [{"relevance": {"direction": "DESC"}}]


def _gql_router(request):
    body = json.loads(request.content.decode())
    query = body["query"]
    if "modFiles" in query:
        return httpx.Response(
            200,
            json={
                "data": {
                    "modFiles": [
                        {
                            "fileId": 35169,
                            "modId": 12604,
                            "name": "SkyUI_5_1_SE",
                            "version": "5.1SE",
                            "description": "7z archive",
                            "sizeInBytes": "2778523",
                            "date": "1506823286",
                            "count": 247340,
                            "totalDownloads": 247340,
                            "uniqueDownloads": 180909,
                            "primary": 1,
                            "categoryId": 7,
                            "uid": "7318624307553",
                            "sqid": "xDLPwfeLO",
                            "uri": "SkyUI_5_1_SE-12604-5-1SE.7z",
                        }
                    ]
                }
            },
        )
    return httpx.Response(200, json={"data": {"mod": _node()}})


async def test_get_profile_merges_mod_and_files(client, respx_mock):
    respx_mock.post(GQL_URL).mock(side_effect=_gql_router)
    profile = await client.get_profile("skyrimspecialedition", 12604, 1704)
    assert profile.mod_id == 12604
    assert profile.name == "SkyUI"
    assert len(profile.files) == 1
    f = profile.files[0]
    assert f.file_id == 35169
    assert f.size_in_bytes == 2778523
    assert f.is_primary is True
    assert f.file_name == "SkyUI_5_1_SE-12604-5-1SE.7z"


async def test_list_files_sorted_newest_first(client, respx_mock):
    """文件列表应按 date 降序排列，最新上传的排在最前面。"""
    respx_mock.post(GQL_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "modFiles": [
                        {"fileId": 1, "name": "old", "date": "1506823286", "sizeInBytes": "1"},
                        {"fileId": 2, "name": "newest", "date": "1798820566", "sizeInBytes": "1"},
                        {"fileId": 3, "name": "middle", "date": "1600000000", "sizeInBytes": "1"},
                    ]
                }
            },
        )
    )
    files = await client.list_files("skyrimspecialedition", 12604, 1704)
    assert [f.file_id for f in files] == [2, 3, 1]
    assert [f.uploaded_timestamp for f in files] == [1798820566, 1600000000, 1506823286]


async def test_get_profile_tolerates_files_failure(client, respx_mock):
    def router(request):
        body = json.loads(request.content.decode())
        if "modFiles" in body["query"]:
            return httpx.Response(200, json={"errors": [{"message": "files unavailable"}]})
        return httpx.Response(200, json={"data": {"mod": _node()}})

    respx_mock.post(GQL_URL).mock(side_effect=router)
    profile = await client.get_profile("skyrimspecialedition", 12604, 1704)
    assert profile.mod_id == 12604
    assert profile.files == []


async def test_graphql_errors_raise(client, respx_mock):
    respx_mock.post(GQL_URL).mock(
        return_value=httpx.Response(200, json={"errors": [{"message": "Mod not found"}]})
    )
    with pytest.raises(NexusApiError):
        await client.list_mods("skyrimspecialedition")
