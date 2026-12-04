from __future__ import annotations

import hashlib
import hmac
import json
import unittest
from typing import Any

import httpx

from mochipaw.games.arknights.skland import (
    DEFAULT_WEB_DID,
    DEFAULT_WEB_PLATFORM,
    DEFAULT_WEB_VNAME,
    SklandAuthError,
    SklandBinding,
    SklandClient,
    choose_binding,
    compute_skland_sign,
    format_skland_characters,
    parse_cred_token,
    redact_secret,
)


class SklandClientTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_cred_token_and_redaction(self) -> None:
        c, t = parse_cred_token(' "mycred123" , "mytoken456" ')
        self.assertEqual(c, "mycred123")
        self.assertEqual(t, "mytoken456")

        c2, t2 = parse_cred_token("cred_only", "sep_token")
        self.assertEqual((c2, t2), ("cred_only", "sep_token"))

        with self.assertRaises(SklandAuthError) as ctx:
            parse_cred_token("secret_value_without_comma")
        # Must never leak the raw secret in error messages
        self.assertNotIn("secret_value_without_comma", str(ctx.exception))

        # Literal browser null/undefined values must be rejected clearly without leaking the valid half
        with self.assertRaises(SklandAuthError) as ctx_null:
            parse_cred_token("null,secret_sign_token_abc123")
        self.assertNotIn("secret_sign_token_abc123", str(ctx_null.exception))
        self.assertIn("cred", str(ctx_null.exception))

        with self.assertRaises(SklandAuthError) as ctx_undef:
            parse_cred_token("valid_cred_xyz987,undefined")
        self.assertNotIn("valid_cred_xyz987", str(ctx_undef.exception))
        self.assertIn("sign_token", str(ctx_undef.exception))

        self.assertEqual(redact_secret("abcdefghij"), "ab***ij")

    def test_compute_skland_sign_matches_official_formula(self) -> None:
        ts = "1700000000"
        path = "/api/v1/game/player/info"
        query = "uid=123456"
        token = "sign_secret_token"

        got_ts, got_sign, header_ca = compute_skland_sign(path, query, token, timestamp=ts)
        self.assertEqual(got_ts, ts)

        expected_ca = json.dumps(
            {
                "platform": DEFAULT_WEB_PLATFORM,
                "timestamp": ts,
                "dId": DEFAULT_WEB_DID,
                "vName": DEFAULT_WEB_VNAME,
            },
            separators=(",", ":"),
        )
        expected_hmac = hmac.new(
            token.encode("utf-8"),
            f"{path}{query}{ts}{expected_ca}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        expected_sign = hashlib.md5(expected_hmac.encode("utf-8")).hexdigest()
        self.assertEqual(got_sign, expected_sign)
        self.assertEqual(header_ca["timestamp"], ts)

    def test_choose_binding_supports_official_and_bilibili(self) -> None:
        bindings = [
            SklandBinding("1001", "OfficialDoc", "官服", 1, is_official=True, is_default=True),
            SklandBinding("2002", "BiliDoc", "B服", 2, is_official=False, is_default=False),
        ]
        # Auto mode matching Bilibili package selects B服 binding
        b_auto = choose_binding(bindings, preferred_channel="auto", arknights_package="com.hypergryph.arknights.bilibili")
        assert b_auto is not None
        self.assertEqual(b_auto.uid, "2002")

        # Auto mode matching official package selects official/default binding
        o_auto = choose_binding(bindings, preferred_channel="auto", arknights_package="com.hypergryph.arknights")
        assert o_auto is not None
        self.assertEqual(o_auto.uid, "1001")

        # Explicit UID overrides channel
        explicit = choose_binding(bindings, preferred_uid="1001", preferred_channel="bilibili")
        assert explicit is not None
        self.assertEqual(explicit.uid, "1001")

    def test_format_skland_characters_skills_modules_and_amiya_tmpl(self) -> None:
        chars = [
            {
                "charId": "char_003_kalts",
                "evolvePhase": 2,
                "level": 90,
                "mainSkillLvl": 7,
                "potentialRank": 2,
                "favorPercent": 200,
                "skills": [
                    {"id": "sk1", "specializeLevel": 0},
                    {"id": "sk2", "specializeLevel": 1},
                    {"id": "sk3", "specializeLevel": 3},
                ],
                "equip": [
                    {"id": "uniequip_001_kalts", "level": 1, "locked": False},  # Original badge (no typeName2)
                    {"id": "uniequip_002_kalts", "level": 3, "locked": False},  # Real module X
                    {"id": "uniequip_003_kalts", "level": 1, "locked": True},   # Locked module Y
                ],
            },
            {
                "charId": "char_002_amiya",
                "evolvePhase": 2,
                "level": 60,
                "mainSkillLvl": 7,
                "tmpl": {
                    "char_002_amiya": {
                        "skills": [{"id": "s1", "specializeLevel": 0}, {"id": "s2", "specializeLevel": 0}, {"id": "s3", "specializeLevel": 3}],
                        "equip": [{"id": "uniequip_001_amiya", "level": 1, "locked": False}],
                    },
                    "char_1001_amiya2": {
                        "skills": [{"id": "g1", "specializeLevel": 0}, {"id": "g2", "specializeLevel": 3}],
                        "equip": [],
                    },
                },
            },
        ]
        equip_map = {
            "uniequip_001_kalts": {"id": "uniequip_001_kalts", "name": "凯尔希证章", "typeIcon": "original"},
            "uniequip_002_kalts": {"id": "uniequip_002_kalts", "name": "Mon2tr", "typeName2": "X"},
            "uniequip_003_kalts": {"id": "uniequip_003_kalts", "name": "医者", "typeName2": "Y"},
            "uniequip_001_amiya": {"id": "uniequip_001_amiya", "name": "阿米娅证章", "typeIcon": "original"},
        }
        op_meta = {
            "char_003_kalts": {"name": "凯尔希", "rarity": 6, "profession": "MEDIC"},
            "char_002_amiya": {"name": "阿米娅", "rarity": 5, "profession": "CASTER"},
            "char_1001_amiya2": {"name": "阿米娅(近卫)", "rarity": 5, "profession": "WARRIOR"},
        }

        ops = format_skland_characters(chars, operator_meta=op_meta, equipment_info_map=equip_map)
        by_id = {op.char_id: op for op in ops}
        self.assertIn("char_003_kalts", by_id)
        kalts = by_id["char_003_kalts"]
        self.assertEqual((kalts.elite, kalts.level), (2, 90))
        self.assertEqual((kalts.skill1, kalts.skill2, kalts.skill3), (7, 8, 10))
        self.assertEqual(kalts.unlocked_modules, {"X": 3})
        self.assertEqual(kalts.max_module_level, 3)

        # Amiya caster + guard forms both parsed from tmpl
        self.assertIn("char_002_amiya", by_id)
        self.assertIn("char_1001_amiya2", by_id)
        self.assertEqual(by_id["char_002_amiya"].max_module_level, 0)  # Original badge ignored
        self.assertEqual(by_id["char_1001_amiya2"].skill2, 10)
        self.assertEqual(by_id["char_1001_amiya2"].skill3, 0)

    async def test_hg_token_exchange_and_auto_refresh_on_expiry(self) -> None:
        calls: list[str] = []
        player_attempts = {"count": 0}

        def _handler(request: httpx.Request) -> httpx.Response:
            calls.append(f"{request.method} {request.url.path}")
            if request.url.path == "/user/oauth2/v2/grant":
                body = json.loads(request.content.decode("utf-8"))
                self.assertEqual(body["appCode"], "4ca99fa6b56cc2ba")
                return httpx.Response(200, json={"status": 0, "data": {"code": "grant_code_xyz"}})
            if request.url.path == "/api/v1/user/auth/generate_cred_by_code":
                return httpx.Response(200, json={"code": 0, "data": {"cred": "fresh_cred", "token": "fresh_sign_tok"}})
            if request.url.path == "/api/v1/game/player/binding":
                self.assertEqual(request.headers.get("cred"), "fresh_cred")
                self.assertTrue(request.headers.get("sign"))
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "list": [
                                {
                                    "appCode": "arknights",
                                    "bindingList": [
                                        {
                                            "uid": "88001234",
                                            "nickName": "BiliDoctor",
                                            "channelName": "B服",
                                            "channelMasterId": 2,
                                            "isOfficial": False,
                                            "isDefault": True,
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                )
            if request.url.path == "/api/v1/game/player/info":
                player_attempts["count"] += 1
                # Simulate expired cred on first attempt to verify transparent refresh via hg_token
                if player_attempts["count"] == 1:
                    return httpx.Response(200, json={"code": 10001, "message": "cred expired"})
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "status": {"name": "BiliDoctor", "level": 120, "ap": {"current": 95, "max": 135}},
                            "chars": [
                                {
                                    "charId": "char_003_kalts",
                                    "evolvePhase": 2,
                                    "level": 80,
                                    "mainSkillLvl": 7,
                                    "skills": [{"specializeLevel": 0}, {"specializeLevel": 0}, {"specializeLevel": 3}],
                                    "equip": [],
                                }
                            ],
                            "equipmentInfoMap": {},
                        },
                    },
                )
            return httpx.Response(404, json={"code": 404})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
            client = SklandClient(
                hg_token="hg_secret_token_abc",
                arknights_package="com.hypergryph.arknights.bilibili",
                http_client=http_client,
            )
            box = await client.fetch_box(
                operator_meta={"char_003_kalts": {"name": "凯尔希", "rarity": 6, "profession": "MEDIC"}}
            )
            self.assertEqual(box.uid, "88001234")
            self.assertEqual(box.channel_name, "B服")
            self.assertFalse(box.is_official)
            self.assertEqual(box.sanity_current, 95)
            self.assertEqual(len(box.operators), 1)
            self.assertEqual(box.operators[0].skill3, 10)
            self.assertEqual(player_attempts["count"], 2)
            self.assertGreaterEqual(calls.count("POST /user/oauth2/v2/grant"), 2)

    async def test_fetch_depot_via_cultivate_player_and_lmd_fallback(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/game/player/binding":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "list": [
                                {
                                    "appCode": "arknights",
                                    "bindingList": [
                                        {"uid": "88001234", "nickName": "BiliDoc", "channelName": "B服", "channelMasterId": 2, "isOfficial": False, "isDefault": True}
                                    ],
                                }
                            ]
                        },
                    },
                )
            if request.url.path == "/api/v1/game/cultivate/player":
                self.assertEqual(request.url.params.get("uid"), "88001234")
                self.assertTrue(request.headers.get("sign"))
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "items": [
                                {"id": "30012", "count": 180},
                                {"id": "30145", "count": 7},
                                {"id": "mod_unlock_token", "count": 12},
                            ],
                            "characters": [],
                        },
                    },
                )
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
            client = SklandClient(
                cred="my_cred,my_sign_token",
                arknights_package="com.hypergryph.arknights.bilibili",
                http_client=http_client,
            )
            depot = await client.fetch_depot(fallback_lmd=980000)
            self.assertEqual(depot.uid, "88001234")
            self.assertEqual(depot.source, "skland_cultivate")
            self.assertEqual(depot.items["30012"], 180)
            self.assertEqual(depot.items["30145"], 7)
            self.assertEqual(depot.items["mod_unlock_token"], 12)
            self.assertEqual(depot.items["4001"], 980000)


if __name__ == "__main__":
    unittest.main()
