import base64
import hashlib
import json
from pathlib import Path
from PIL import Image
from types import SimpleNamespace

import jsonschema
import pytest

from attendance_core.attendance_bridge import Attendance, verify_dispatch_gate
from attendance_core.bridge import settings
from attendance_core.cli_runner import _validate_structured_payload
from attendance_core.local_carousel import (
    build_demo_studio_carousel,
    demo_visual_catalog_request,
    resolve_local_carousel_actions,
)
from attendance_core.result import CLI_OUTPUT_SCHEMA, LOCAL_CAROUSEL_CATALOG_ID, validate_actions

@pytest.fixture
def demo_profile(tmp_path):
    profile = tmp_path / "studio-demo"
    assets = profile / "assets"
    assets.mkdir(parents=True)
    entries = []
    for name in ("Exemplo A", "Exemplo B", "Exemplo C", "Exemplo D", "Exemplo E"):
        slug = name.lower().replace(" ", "-")
        path = assets / f"{slug}.jpg"
        Image.new("RGB", (16, 16), "white").save(path)
        data = path.read_bytes()
        entries.append({
            "name": name,
            "local_file": f"attendance/profiles/studio-demo/assets/{slug}.jpg",
            "source_url": f"https://portfolio.example.invalid/assets/{slug}.webp",
            "source_format": "image/webp",
            "output_format": "image/jpeg",
            "site_status": "estudo conceitual fictício; não é trabalho de cliente",
            "bytes": len(data),
            "width": 16,
            "height": 16,
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    _private_json(profile / "asset_manifest.json", {
        "source": "https://portfolio.example.invalid/", "assets": entries,
    })
    return profile
TEST_CHAT = "12025550125@s.whatsapp.net"


def _private_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_demo_gallery_builds_valid_carousel_from_local_jpegs(demo_profile):
    manifest = demo_profile / "asset_manifest.json"
    result = build_demo_studio_carousel(
        manifest,
        allowed_url_hosts=["portfolio.example.invalid"],
    )
    validate_actions(result, allowed_url_hosts=["portfolio.example.invalid"])

    action = result["actions"][0]
    assert action["operation"] == "carousel"
    assert "ilustrações" in action["body"]["Body"]
    assert "não trabalhos de clientes" in action["body"]["Body"]
    assert len(action["body"]["Cards"]) == 5
    manifest_assets = {
        asset["name"]: asset
        for asset in json.loads(manifest.read_text(encoding="utf-8"))["assets"]
    }
    for card in action["body"]["Cards"]:
        assert "Estudo conceitual" in card["Body"]
        assert "não é trabalho de cliente" in card["Body"]
        assert card["Buttons"] == [
            {
                "type": "cta_url",
                "title": "Ver no site",
                "url": "https://portfolio.example.invalid/#trabalhos",
            }
        ]
        encoded = card["Image"].removeprefix("data:image/jpeg;base64,")
        image = base64.b64decode(encoded, validate=True)
        assert image.startswith(b"\xff\xd8\xff")
        name = card["Body"].split(" — ", 1)[0]
        assert len(image) == manifest_assets[name]["bytes"]
        assert hashlib.sha256(image).hexdigest() == manifest_assets[name]["sha256"]


def test_model_can_request_only_fixed_local_catalog_and_not_emit_image_data():
    local_request = {
        "actions": [
            {
                "operation": "local_carousel",
                "body": {"CatalogId": LOCAL_CAROUSEL_CATALOG_ID},
            }
        ]
    }
    strict_payload = {
        "actions": [
            {
                "operation": "local_carousel",
                "body": {
                    "Body": None,
                    "LinkPreview": None,
                    "Buttons": None,
                    "Footer": None,
                    "Header": None,
                    "Title": None,
                    "Image": None,
                    "Cards": None,
                    "CatalogId": LOCAL_CAROUSEL_CATALOG_ID,
                },
            }
        ],
        "actions_ref": None,
    }
    jsonschema.validate(strict_payload, CLI_OUTPUT_SCHEMA)
    assert json.loads(_validate_structured_payload(strict_payload)) == local_request
    with pytest.raises(ValueError, match="invalid local carousel request"):
        validate_actions(
            {"actions": [{"operation": "local_carousel", "body": {"CatalogId": "other"}}]},
            from_model=True,
        )
    with pytest.raises(ValueError, match="base64 image not allowed"):
        validate_actions(
            {
                "actions": [
                    {
                        "operation": "carousel",
                        "body": {
                            "Body": "Test",
                            "Cards": [
                                {
                                    "Body": "Test",
                                    "Image": "data:image/jpeg;base64,/9j/",
                                    "Buttons": [{"type": "cta_url", "title": "Ver", "url": "https://portfolio.example.invalid/"}],
                                },
                                {
                                    "Body": "Test",
                                    "Image": "https://portfolio.example.invalid/test.jpg",
                                    "Buttons": [{"type": "cta_url", "title": "Ver", "url": "https://portfolio.example.invalid/"}],
                                },
                            ],
                        },
                    }
                ]
            },
            from_model=True,
            allowed_url_hosts=["portfolio.example.invalid"],
        )


def test_demo_profile_rejects_direct_carousel_urls():
    direct_carousel = {
        "actions": [
            {
                "operation": "carousel",
                "body": {
                    "Body": "Referências visuais",
                    "Cards": [
                        {
                            "Body": "Imagem conceitual",
                            "Image": "https://portfolio.example.invalid/wp-content/gallery/example.webp",
                            "Buttons": [
                                {
                                    "type": "cta_url",
                                    "title": "Ver no site",
                                    "url": "https://portfolio.example.invalid/#trabalhos",
                                }
                            ],
                        }
                    ],
                },
            }
        ]
    }
    with pytest.raises(ValueError, match="validated local catalog"):
        resolve_local_carousel_actions(direct_carousel, config={"agent_id": "studio-demo"})


def test_visual_catalog_fallback_requires_explicit_positive_request_and_local_scope(demo_profile):
    config = {
        "agent_id": "studio-demo",
        "local_carousel_manifest_file": str((demo_profile / "asset_manifest.json").resolve()),
        "demo_visual_catalog_fallback_enabled": True,
    }
    expected = {
        "actions": [
            {
                "operation": "local_carousel",
                "body": {"CatalogId": LOCAL_CAROUSEL_CATALOG_ID},
            }
        ]
    }
    assert demo_visual_catalog_request("Me mostra exemplos visuais da Estúdio Exemplo", config=config) == expected
    assert demo_visual_catalog_request("Quero o carrossel", config=config) == expected
    assert demo_visual_catalog_request("Quanto custa um carrossel?", config=config) is None
    assert demo_visual_catalog_request("Não quero o carrossel", config=config) is None

    disabled = {**config, "demo_visual_catalog_fallback_enabled": False}
    other_profile = {**config, "agent_id": "other-agent"}
    assert demo_visual_catalog_request("Quero o carrossel", config=disabled) is None
    assert demo_visual_catalog_request("Quero o carrossel", config=other_profile) is None


def test_visual_catalog_fallback_setting_requires_fsd_manifest(tmp_path):
    config_path = _private_json(
        tmp_path / "config.json",
        {
            "dispatch_enabled": False,
            "policy_approved": False,
            "allow_all_private": False,
            "allowed_chats": [],
            "agent_id": "studio-demo",
            "demo_visual_catalog_fallback_enabled": True,
        },
    )
    with pytest.raises(ValueError, match="demo visual catalog fallback requires"):
        settings(config_path)


def test_gallery_rejects_host_broadening_and_tampered_image(demo_profile):
    manifest = demo_profile / "asset_manifest.json"
    with pytest.raises(ValueError, match="exact portfolio.example.invalid"):
        build_demo_studio_carousel(
            manifest,
            allowed_url_hosts=["portfolio.example.invalid", "cdn.example.com"],
        )

    path = demo_profile / "assets" / "exemplo-a.jpg"
    path.write_bytes(path.read_bytes() + b"tampered")
    with pytest.raises(ValueError, match="size mismatch|digest mismatch"):
        build_demo_studio_carousel(manifest, allowed_url_hosts=["portfolio.example.invalid"])


def test_demo_profile_example_is_restricted_and_dispatch_stays_disabled(tmp_path):
    example = json.loads((Path(__file__).resolve().parents[1] / "deploy" / "config.example.json").read_text())
    example.update(agent_id="studio-demo", allowed_chats=[TEST_CHAT],
                   allowed_url_hosts=["portfolio.example.invalid"],
                   instance_ids=["REPLACE_WITH_VERIFIED_INTERNAL_INSTANCE_ID"])
    config_path = _private_json(tmp_path / "config.json", example)
    config = settings(config_path)
    verify_dispatch_gate(config)

    assert config["agent_id"] == "studio-demo"
    assert config["dispatch_enabled"] is False
    assert config["policy_approved"] is False
    assert config["allow_all_private"] is False
    assert config["allowed_chats"] == [TEST_CHAT]
    assert config["allowed_url_hosts"] == ["portfolio.example.invalid"]
    assert config["automatic_group_replies"] is False
    assert config["allowed_groups"] == []
    assert config["demo_visual_catalog_fallback_enabled"] is False
    assert config["instance_ids"] == ["REPLACE_WITH_VERIFIED_INTERNAL_INSTANCE_ID"]


@pytest.mark.asyncio
async def test_local_gallery_execution_uses_only_mock_transport_and_allowed_test_chat(tmp_path, demo_profile):
    manifest = demo_profile / "asset_manifest.json"
    chat = TEST_CHAT
    event_id = "demo-local-gallery-offline-test"
    config_path = _private_json(
        tmp_path / "config.json",
        {
            "dispatch_enabled": True,
            "context_isolation_verified": True,
            "policy_approved": True,
            "allow_all_private": False,
            "allowed_chats": [TEST_CHAT],
            "allowed_url_hosts": ["portfolio.example.invalid"],
            "excluded_chats": [],
            "chat_aliases": {},
            "instance_ids": ["offline-mock-instance"],
            "agent_id": "studio-demo",
            "local_carousel_manifest_file": str(manifest.resolve()),
            "demo_visual_catalog_fallback_enabled": True,
            "reply_mode": "actions",
            "engine": "codex",
            "online_hours_guard_enabled": False,
            "allow_manager": False,
        },
    )
    bridge = Attendance(config_path, tmp_path / "bridge.sqlite")
    event_payload = {
        "chat_jid": chat,
        "message_id": event_id,
        "instance_id": "offline-mock-instance",
        "text": "Me mostra exemplos visuais da Estúdio Exemplo",
    }
    with bridge.db() as db:
        db.execute(
            "INSERT INTO activity(chat,human_until,latest) VALUES(?,?,?)",
            (chat, 0, json.dumps(event_payload)),
        )
        db.execute(
            "INSERT INTO events(id,payload,state,created,updated) VALUES(?,?,?,?,?)",
            ("offline-event", json.dumps(event_payload), "running", 1, 1),
        )

    calls = []

    async def mock_mcp(arguments):
        calls.append(arguments)
        return SimpleNamespace(is_error=False, data={"status": "mock-accepted"}, content=[])

    bridge.call_mcp = mock_mcp
    answer = json.dumps({"actions": []})
    await bridge.on_finished(event_payload, answer)

    carousel_calls = [call for call in calls if call["path_template"] == "/chat/send/carousel"]
    assert len(carousel_calls) == 1
    sent = carousel_calls[0]
    assert sent["instance_id"] == "offline-mock-instance"
    assert sent["body"]["Phone"] == chat
    assert len(sent["body"]["Cards"]) == 5
    assert all(card["Image"].startswith("data:image/jpeg;base64,") for card in sent["body"]["Cards"])
    assert all(card["Buttons"][0]["url"] == "https://portfolio.example.invalid/#trabalhos" for card in sent["body"]["Cards"])
    manifest_assets = {
        asset["name"]: asset
        for asset in json.loads(manifest.read_text(encoding="utf-8"))["assets"]
    }
    for card in sent["body"]["Cards"]:
        name = card["Body"].split(" — ", 1)[0]
        image = base64.b64decode(card["Image"].split(",", 1)[1], validate=True)
        assert hashlib.sha256(image).hexdigest() == manifest_assets[name]["sha256"]
    assert all(call["instance_id"] == "offline-mock-instance" for call in calls)


def test_demo_policy_routes_visual_requests_to_the_fixed_catalog_only():
    request = demo_visual_catalog_request("Pode mostrar exemplos visuais?", config={
        "agent_id": "studio-demo",
        "demo_visual_catalog_fallback_enabled": True,
        "local_carousel_manifest_file": "/tmp/example-manifest.json",
    })
    assert request == {"actions": [{"operation": "local_carousel", "body": {
        "CatalogId": LOCAL_CAROUSEL_CATALOG_ID,
    }}]}
