import httpx
import pytest

from src.services.nexus.client import NexusApiError, NexusClient
from src.services.nexus.constants import pick_nexus_game_match
from src.services.nexus.models import NexusModRecord, bbcode_to_text


@pytest.fixture
async def client():
    c = NexusClient("test-key", version="1.0.0-test")
    yield c
    await c.aclose()


def test_empty_key_is_rejected():
    with pytest.raises(NexusApiError):
        NexusClient("")


async def test_validate_sends_app_headers(client, respx_mock):
    route = respx_mock.get("https://api.nexusmods.com/v1/users/validate.json").mock(
        return_value=httpx.Response(200, json={"user_id": 1, "name": "tester", "is_premium": False})
    )
    data = await client.validate()
    assert data["name"] == "tester"
    headers = route.calls.last.request.headers
    assert headers["apikey"] == "test-key"
    assert headers["Application-Name"] == "d3dxSkinManagePlus"
    assert headers["Application-Version"] == "1.0.0-test"


async def test_get_game_parses_categories(client, respx_mock):
    respx_mock.get("https://api.nexusmods.com/v1/games/stellarblade.json").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 7804,
                "name": "Stellar Blade",
                "domain_name": "stellarblade",
                "mods": 3464,
                "file_count": 1,
                "downloads": 2,
                "categories": [
                    {"category_id": 1, "name": "Stellar Blade", "parent_category": False},
                    {"category_id": 2, "name": "Miscellaneous", "parent_category": 1},
                    {"category_id": 6, "name": "Gameplay", "parent_category": 1},
                ],
            },
        )
    )
    game = await client.get_game("stellarblade")
    assert game.domain_name == "stellarblade"
    assert [c.name for c in game.categories] == ["Stellar Blade", "Miscellaneous", "Gameplay"]
    assert game.categories[0].parent_category is False
    assert game.categories[1].parent_category == 1


async def test_401_raises_friendly_error(client, respx_mock):
    respx_mock.get("https://api.nexusmods.com/v1/users/validate.json").mock(
        return_value=httpx.Response(401, json={"message": "bad key"})
    )
    with pytest.raises(NexusApiError):
        await client.validate()


def test_pick_game_match_exact_and_ambiguous():
    games = [
        {"name": "Stellar Blade", "domain_name": "stellarblade"},
        {"name": "Stellar Blade II", "domain_name": "stellarblade2"},
    ]
    assert pick_nexus_game_match(games, "stellar blade") == "stellarblade"
    assert pick_nexus_game_match(games, "Stellar") is None  # 两个子串命中，无法确定
    assert pick_nexus_game_match([], "Stellar Blade") is None


def test_bbcode_to_text_strips_markup():
    assert bbcode_to_text("[b]Hello[/b] [size=5]World[/size]") == "Hello World"


def test_bbcode_to_text_strips_alignment_and_br():
    text = bbcode_to_text("[center]Title[/center]<br />[left]Body[/left]<br />End")
    assert text == "Title\nBody\nEnd"
    assert "<br" not in text and "[center]" not in text and "[left]" not in text


def test_record_from_api_defaults():
    record = NexusModRecord.from_api({"mod_id": 1, "name": "x"})
    assert record.mod_id == 1
    assert record.contains_adult_content is False
