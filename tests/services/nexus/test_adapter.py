from src.services.nexus.adapter import bbcode_to_html, nexus_profile_to_gb, nexus_record_to_gb
from src.services.nexus.models import NexusModFile, NexusModProfile, NexusModRecord


def _record(**overrides):
    base = {
        "mod_id": 4509,
        "uid": 1,
        "name": "Panther",
        "author": "kkhaike",
        "version": "1",
        "category_id": 5,
        "contains_adult_content": True,
        "mod_downloads": 120,
        "endorsement_count": 2,
        "picture_url": "https://example.com/p.jpg",
        "summary": "summary",
        "description": "[b]Hello[/b] world",
        "domain_name": "stellarblade",
        "game_id": 7804,
        "created_timestamp": 1,
        "updated_timestamp": 2,
    }
    base.update(overrides)
    return NexusModRecord.from_api(base)


def test_record_to_gb_preserves_identity():
    gb = nexus_record_to_gb(_record())
    assert gb.mod_id == 4509
    assert gb.name == "Panther"
    assert gb.submitter.name == "kkhaike"
    assert gb.page_url == "https://www.nexusmods.com/stellarblade/mods/4509"
    assert gb.is_nsfw is True
    assert gb.download_count == 120


def test_profile_to_gb_maps_files_and_previews():
    profile = NexusModProfile(
        **_record().__dict__,
        files=[
            NexusModFile.from_api(
                {
                    "file_id": 19769,
                    "name": "Panther CNS",
                    "version": "1",
                    "category_name": "MAIN",
                    "is_primary": True,
                    "size_in_bytes": 96666405,
                    "file_name": "Panther.zip",
                    "uploaded_timestamp": 1798820566,
                    "uploaded_time": "2027-01-01T16:22:46.000+00:00",
                }
            )
        ],
    )
    gb = nexus_profile_to_gb(profile)
    assert gb.preview_images == ["https://example.com/p.jpg"]
    assert gb.files[0].file_id == 19769
    assert gb.files[0].size_bytes == 96666405
    assert gb.files[0].download_url == ""  # 只读：无下载 URL
    assert "<b>Hello</b>" in gb.description_html
    assert gb.updates == [] and gb.has_updates is False


def test_profile_to_gb_extracts_description_images():
    profile = NexusModProfile(
        **_record(
            description="[img]https://example.com/1.png[/img] text [img]https://example.com/2.png[/img] [img]https://example.com/1.png[/img]"
        ).__dict__,
    )
    gb = nexus_profile_to_gb(profile)
    # 主图打头，描述图按出现顺序去重。
    assert gb.preview_images == [
        "https://example.com/p.jpg",
        "https://example.com/1.png",
        "https://example.com/2.png",
    ]


def test_bbcode_to_html_converts_img_tags():
    html = bbcode_to_html("[center][img]https://example.com/1.png[/img][/center]")
    assert '<img src="https://example.com/1.png">' in html


def test_bbcode_to_html_escapes_and_converts():
    html = bbcode_to_html("[b]Bold[/b] <script>alert(1)</script>")
    assert "<b>Bold</b>" in html
    assert "<script>" not in html


def test_bbcode_to_html_converts_raw_html_line_breaks():
    """Nexus 混排的 <br/> 应渲染为换行，不能显示成字面量。"""
    html = bbcode_to_html("first<br/>second<br>third")
    assert "first<br>second<br>third" in html
    assert "&lt;br" not in html


def test_bbcode_to_html_converts_raw_html_blocks_and_inline():
    html = bbcode_to_html("<p>one</p><p><b>bold</b> and <i>it</i></p>")
    assert "&lt;p" not in html
    assert "one" in html
    assert "<b>bold</b>" in html
    assert "<i>it</i>" in html


def test_bbcode_to_html_strips_alignment_bbcode():
    html = bbcode_to_html("[center]Title[/center]<br />[left]Body[/left]")
    assert "[center]" not in html and "[left]" not in html
    assert "Title" in html and "Body" in html
    assert "&lt;br" not in html
