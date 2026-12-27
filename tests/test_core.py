from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

from app.admin_actions import AdminActionError, restore_log_entry
from app.ai import AIJudge, AIResponseError, AIResult, JudgeOutcome, parse_ai_content
from app.bot import Runtime, _is_new_member, on_join_request, on_message
from app.config import EnvConfig
from app.normalize import compact_text, normalize_for_match, normalize_text
from app.prefilter import evaluate_prefilter
from app.repository import Database
from app.utils import day_key, load_tz, to_iso, utcnow


def build_env(**overrides: str) -> EnvConfig:
    values = {
        "AI_API_KEY": "test-ai-key",
        "AI_BASE_URL": "https://ai.example.test/v1",
        "AI_MODEL": "test-chat",
        "AI_VISION_MODEL": "test-vision",
        "AI_TIMEOUT_SECONDS": "2",
        "WEBUI_USERNAME": "admin",
        "WEBUI_PASSWORD": "a-strong-web-password",
        "WEBUI_SECRET_KEY": "a-very-long-test-session-secret",
    }
    values.update(overrides)
    with mock.patch.dict(os.environ, values, clear=True):
        return EnvConfig.from_env(dotenv=False)


def build_runtime(repo: Database, *, env: EnvConfig | None = None, ai: object | None = None) -> Runtime:
    env = env or build_env()
    return Runtime(
        env=env,
        repo=repo,
        ai=ai if ai is not None else AIJudge(env, repo),  # type: ignore[arg-type]
        tz=load_tz(env.timezone),
    )


class StaticAI:
    """Text judge stub returning a fixed result and recording calls."""

    def __init__(self, result: AIResult | None = None) -> None:
        self.result = result or AIResult(False, 0.05, "正常聊天", "none")
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def judge_text(self, text: str, **kwargs: object) -> JudgeOutcome:
        self.calls.append((text, kwargs))
        return JudgeOutcome(self.result, False)


class BlockingAI:
    """Blocks inside judge_text so a concurrent update can race the claimed handler."""

    def __init__(self) -> None:
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def judge_text(self, text: str, **kwargs: object) -> JudgeOutcome:
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return JudgeOutcome(AIResult(True, 0.95, "招揽广告", "promo"), False)


class FakeBot:
    def __init__(self) -> None:
        self.deleted: list[dict[str, object]] = []
        self.bans: list[dict[str, object]] = []
        self.sent_messages: list[dict[str, object]] = []

    async def delete_message(self, **kwargs: object) -> None:
        self.deleted.append(dict(kwargs))

    async def ban_chat_sender_chat(self, **kwargs: object) -> None:
        self.bans.append(dict(kwargs))

    async def ban_chat_member(self, **kwargs: object) -> None:
        self.bans.append(dict(kwargs))

    async def restrict_chat_member(self, **kwargs: object) -> None:
        return None

    async def decline_chat_join_request(self, **kwargs: object) -> None:
        return None

    async def send_message(self, **kwargs: object) -> None:
        self.sent_messages.append(dict(kwargs))

    async def get_chat_member(self, chat_id: int, user_id: int) -> SimpleNamespace:
        return SimpleNamespace(status="member")


def make_group(*, chat_id: int, title: str = "测试群") -> SimpleNamespace:
    return SimpleNamespace(id=chat_id, type="supergroup", title=title, username=None)


def make_message(
    *,
    chat_id: int,
    sender_chat: object | None,
    from_user: object | None,
    message_id: int,
    text: str,
    edit_date: object | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        message_id=message_id,
        chat_id=chat_id,
        text=text,
        caption=None,
        photo=[],
        from_user=from_user,
        sender_chat=sender_chat,
        forward_origin=None,
        is_automatic_forward=False,
        edit_date=edit_date,
    )


class NormalizeAndPrefilterTests(unittest.TestCase):
    def test_fullwidth_zero_width_and_homophone_normalization(self) -> None:
        self.assertEqual(normalize_text("加\u200b微\u200d信"), "加微信")
        self.assertEqual(normalize_for_match(normalize_text("加薇芯")), "加微信")
        self.assertEqual(compact_text(normalize_text("兼 职")), "兼职")
        self.assertEqual(normalize_for_match(normalize_text("ＶＸ")), "微信")
        self.assertIn("VX", normalize_text("Ｖ\u200bＸ"))

    def test_plain_chat_is_filtered_locally(self) -> None:
        result = evaluate_prefilter("今天天气不错，大家记得带伞。")
        self.assertFalse(result.suspicious)
        self.assertEqual(result.risk, 0)

    def test_safe_greeting_is_skipped_for_new_member_but_not_forward(self) -> None:
        strict_greeting = evaluate_prefilter("大家好", strict=True)
        self.assertFalse(strict_greeting.suspicious)
        self.assertTrue(strict_greeting.safe_greeting)

        forced_greeting = evaluate_prefilter("大家好", strict=True, force=True)
        self.assertTrue(forced_greeting.suspicious)

        forced_old = evaluate_prefilter("hello", strict=False, force=True)
        self.assertTrue(forced_old.suspicious)
        self.assertIn("转发或频道马甲", " ".join(forced_old.reasons))

    def test_new_member_non_greeting_is_always_checked(self) -> None:
        result = evaluate_prefilter("今天天气不错，大家记得带伞。", strict=True)
        self.assertTrue(result.suspicious)
        self.assertIn("新成员观察期严查", result.reasons)

    def test_ads_and_obfuscated_variants_are_suspicious(self) -> None:
        for text in (
            "兼职刷单 日赚500 加微信",
            "加薇芯了解项目",
            "加\u200b微\u200d信领取福利",
            "新品上线 https://example.com",
            "有优惠，联系 @seller_name 咨询",
        ):
            with self.subTest(text=text):
                self.assertTrue(evaluate_prefilter(text).suspicious)

    def test_disabled_prefilter_marks_nonempty_for_model(self) -> None:
        result = evaluate_prefilter("普通聊天", enabled=False)
        self.assertTrue(result.suspicious)
        self.assertEqual(result.risk, 99)
        empty = evaluate_prefilter("", enabled=False)
        self.assertFalse(empty.suspicious)

    def test_observation_period_uses_hours_or_message_count(self) -> None:
        from app.settings_schema import default_settings

        settings = default_settings()
        now = utcnow()
        fresh = {"joined_at": to_iso(now - timedelta(hours=1)), "message_count": 99}
        old_newbie = {"joined_at": to_iso(now - timedelta(days=3)), "message_count": 3}
        settled = {"joined_at": to_iso(now - timedelta(days=3)), "message_count": 6}
        self.assertTrue(_is_new_member(fresh, settings, now))
        self.assertTrue(_is_new_member(old_newbie, settings, now))
        self.assertFalse(_is_new_member(settled, settings, now))


class AIResponseParsingTests(unittest.TestCase):
    def test_parses_fenced_json_and_normalizes_percent_score(self) -> None:
        content = '```json\n{"is_ad": true, "score": 85, "reason": "引流", "category": "promo"}\n```'
        result = parse_ai_content(content)
        self.assertTrue(result.is_ad)
        self.assertAlmostEqual(result.score, 0.85)
        self.assertEqual(result.category, "promo")

    def test_false_positive_forces_none_and_unknown_category_falls_back(self) -> None:
        non_ad = parse_ai_content('{"is_ad": false, "score": 0.1, "reason": "聊天", "category": "promo"}')
        self.assertEqual(non_ad.category, "none")
        odd = parse_ai_content('{"is_ad": true, "score": "0.7", "reason": "x", "category": "spam"}')
        self.assertEqual(odd.category, "other")

    def test_bad_json_or_missing_field_raises(self) -> None:
        for content in ("not json", '{"is_ad": true}', '{"is_ad": true, "score": "x", "reason": "x", "category": "promo"}'):
            with self.subTest(content=content):
                with self.assertRaises(AIResponseError):
                    parse_ai_content(content)


class AIJudgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.repo = Database(Path(self.tempdir.name) / "core.db")

    async def test_judge_text_uses_json_mode_and_then_cache(self) -> None:
        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content))
            content = '{"is_ad": true, "score": 0.91, "reason": "拉人兼职", "category": "fraud"}'
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        env = build_env()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            judge = AIJudge(env, self.repo, client=client)
            settings = self.repo.get_settings()
            now = utcnow()
            first = await judge.judge_text("加微信兼职刷单", strict=True, feedback=[], settings=settings, now=now)
            second = await judge.judge_text("加微信兼职刷单", strict=True, feedback=[], settings=settings, now=now)

        self.assertFalse(first.cached)
        self.assertTrue(second.cached)
        self.assertTrue(first.result.is_ad)
        self.assertEqual(first.result.category, "fraud")
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["model"], "test-chat")
        self.assertEqual(captured[0]["response_format"], {"type": "json_object"})
        self.assertEqual(captured[0]["temperature"], 0)

    async def test_feedback_change_invalidates_cache(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"is_ad": false, "score": 0.05, "reason": "正常", "category": "none"}'}}]},
            )

        env = build_env()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            judge = AIJudge(env, self.repo, client=client)
            settings = self.repo.get_settings()
            now = utcnow()
            first = await judge.judge_text("同样的文字", strict=False, feedback=[], settings=settings, now=now)
            second = await judge.judge_text(
                "同样的文字", strict=False, feedback=["管理员说这句是正常聊天"], settings=settings, now=now
            )
        self.assertFalse(first.cached)
        self.assertFalse(second.cached)
        self.assertFalse(second.result.is_ad)

    async def test_json_mode_400_falls_back_without_response_format(self) -> None:
        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            bodies.append(body)
            if "response_format" in body:
                return httpx.Response(400, text="response_format unsupported")
            return httpx.Response(
                200, json={"choices": [{"message": {"content": '{"is_ad": true, "score": 0.8, "reason": "广告", "category": "promo"}'}}]}
            )

        env = build_env()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            judge = AIJudge(env, self.repo, client=client)
            outcome = await judge.judge_text(
                "推广内容", strict=False, feedback=[], settings=self.repo.get_settings(), now=utcnow()
            )
        self.assertEqual(len(bodies), 2)
        self.assertIn("response_format", bodies[0])
        self.assertNotIn("response_format", bodies[1])
        self.assertTrue(outcome.result.is_ad)

    async def test_vision_request_is_sent_and_cached(self) -> None:
        requests: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            requests.append(payload)
            images = [part for part in payload["messages"][0]["content"] if part.get("type") == "image_url"]
            self.assertEqual(len(images), 1)
            self.assertTrue(images[0]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
            content = '{"is_ad": true, "score": 0.88, "reason": "图片含引流二维码", "category": "promo"}'
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        env = build_env()
        assert env.vision_configured
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            judge = AIJudge(env, self.repo, client=client)
            settings = self.repo.get_settings()
            now = utcnow()
            first = await judge.judge_image(
                b"fake-jpeg-bytes", mime_type="image/jpeg", caption="扫码领福利", strict=True,
                feedback=[], file_unique_id="photo-1", settings=settings, now=now,
            )
            second = await judge.judge_image(
                b"fake-jpeg-bytes", mime_type="image/jpeg", caption="扫码领福利", strict=True,
                feedback=[], file_unique_id="photo-1", settings=settings, now=now,
            )
        self.assertFalse(first.cached)
        self.assertTrue(second.cached)
        self.assertEqual(requests[0]["model"], "test-vision")
        self.assertEqual(first.result.category, "promo")


class RepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.repo = Database(Path(self.tempdir.name) / "repo.db")
        self.now = utcnow()
        self.chat_id = -1001234567890
        self.user_id = 501
        self.repo.register_message(
            chat_id=self.chat_id, chat_title="测试群", chat_username="testgroup",
            user_id=self.user_id, username="seller", display_name="卖家", now=self.now,
        )

    def _new_log(self, **overrides: object) -> int:
        data: dict[str, object] = {
            "created_at": to_iso(self.now),
            "chat_id": self.chat_id,
            "chat_title": "测试群",
            "message_id": 10,
            "user_id": self.user_id,
            "username": "seller",
            "display_name": "卖家",
            "actor_type": "user",
            "source": "text",
            "original_text": "兼职刷单 加微信",
            "normalized_text": "兼职刷单 加微信",
            "is_ad": 1,
            "score": 0.92,
            "threshold": 0.75,
            "category": "fraud",
            "reason": "明显广告",
            "model": "test-chat",
            "punishment": "mute",
        }
        data.update(overrides)
        return self.repo.create_log(data)

    def test_strikes_pool_whitelist_and_release_flow(self) -> None:
        log1 = self._new_log()
        first = self.repo.apply_strike_and_pool(
            log_id=log1, chat_id=self.chat_id, chat_title="测试群", user_id=self.user_id,
            username="seller", display_name="卖家", category="fraud", reason="明显广告",
            text="兼职刷单 加微信", score=0.92, pool_ttl_days=30, now=self.now,
        )
        self.assertEqual(first, {"member_strikes": 1, "pool_strikes": 1})
        hit = self.repo.pool_hit(self.user_id, self.now + timedelta(days=1))
        self.assertIsNotNone(hit)
        self.assertEqual(hit["strikes"], 1)
        self.assertEqual(len(self.repo.get_samples(self.user_id)), 1)

        expires = self.now + timedelta(days=2)
        whitelist_id = self.repo.add_whitelist(
            chat_id=self.chat_id, user_id=self.user_id, username="seller", reason="误杀加白",
            added_by="web:admin", expires_at=expires,
        )
        updated_id = self.repo.add_whitelist(
            chat_id=self.chat_id, user_id=self.user_id, username="seller", reason="更新加白",
            added_by="web:admin", expires_at=expires,
        )
        self.assertEqual(whitelist_id, updated_id)
        self.assertEqual(self.repo.list_whitelist(search="seller")["total"], 1)
        self.assertTrue(self.repo.is_whitelisted(self.chat_id, self.user_id, self.now))
        self.assertFalse(self.repo.is_whitelisted(self.chat_id, self.user_id, expires + timedelta(seconds=1)))

        released = self.repo.release_user(
            user_id=self.user_id, username="seller", chat_id=self.chat_id,
            actor="web:admin", reason="申诉通过", whitelist_days=7,
        )
        self.assertTrue(released["pool_cleared"])
        self.assertEqual(released["member_rows"], 1)
        self.assertIsNone(self.repo.pool_hit(self.user_id, self.now))
        member = self.repo.get_member(self.chat_id, self.user_id)
        self.assertEqual(member["strikes"], 0)
        self.assertTrue(self.repo.is_whitelisted(self.chat_id, self.user_id, self.now + timedelta(days=1)))

    def test_restore_rolls_back_strike_pool_and_feeds_feedback_bank(self) -> None:
        log_id = self._new_log()
        self.repo.apply_strike_and_pool(
            log_id=log_id, chat_id=self.chat_id, chat_title="测试群", user_id=self.user_id,
            username="seller", display_name="卖家", category="fraud", reason="明显广告",
            text="兼职刷单 加微信", score=0.92, pool_ttl_days=30, now=self.now,
        )
        self.repo.update_log(log_id, strike_applied=1)  # bot does this right after apply_strike_and_pool
        self.assertIsNotNone(self.repo.active_log_for_message(self.chat_id, 10))

        restored = self.repo.mark_restored(
            log_id, actor="web:admin", restored_message_id=777, feedback_text="这是正常讨论兼职",
        )
        self.assertIsNotNone(restored)
        self.assertIsNotNone(restored["restored_at"])
        self.assertEqual(restored["restored_message_id"], 777)
        self.assertEqual(self.repo.get_member(self.chat_id, self.user_id)["strikes"], 0)
        pool = self.repo.get_pool_record(self.user_id)
        self.assertEqual(pool["strikes"], 0)
        self.assertEqual(pool["sample_count"], 0)
        self.assertIsNone(self.repo.pool_hit(self.user_id, self.now))
        self.assertIsNone(self.repo.active_log_for_message(self.chat_id, 10))
        self.assertEqual(self.repo.get_samples(self.user_id)[0]["is_false_positive"], 1)
        self.assertIn("这是正常讨论兼职", self.repo.recent_feedback(self.chat_id))
        self.assertEqual(self.repo.list_logs(restored="yes")["total"], 1)
        # A second restore is refused atomically.
        self.assertIsNone(
            self.repo.mark_restored(log_id, actor="web:admin", restored_message_id=None, feedback_text="again")
        )

    def test_cleanup_expires_pool_whitelist_and_cache(self) -> None:
        log_id = self._new_log()
        self.repo.apply_strike_and_pool(
            log_id=log_id, chat_id=self.chat_id, chat_title="测试群", user_id=self.user_id,
            username="seller", display_name="卖家", category="fraud", reason="广告",
            text="广告", score=0.9, pool_ttl_days=30, now=self.now,
        )
        self.repo.add_whitelist(
            chat_id=self.chat_id, user_id=self.user_id, username="seller", reason="临时",
            added_by="web:admin", expires_at=self.now + timedelta(days=2),
        )
        self.repo.set_ai_cache(
            kind="text", key="cache-key", model="test-chat",
            result={"is_ad": False, "score": 0.1, "reason": "x", "category": "none"},
            expires_at=self.now + timedelta(days=1), now=self.now,
        )
        later = self.now + timedelta(days=31)
        removed = self.repo.cleanup_expired(now=later)
        self.assertEqual(removed, {"pool": 1, "whitelist": 1, "cache": 1})
        self.assertIsNone(self.repo.pool_hit(self.user_id, self.now + timedelta(days=1)))
        self.assertIsNone(self.repo.get_pool_record(self.user_id))

    def test_settings_are_validated_and_persisted(self) -> None:
        updated = self.repo.update_settings({"threshold": 0.8, "ai_enabled": False}, "web:admin")
        self.assertAlmostEqual(updated["threshold"], 0.8)
        self.assertFalse(updated["ai_enabled"])
        self.assertAlmostEqual(self.repo.get_settings()["threshold"], 0.8)
        with self.assertRaises(ValueError):
            self.repo.update_settings({"threshold": 0.30}, "web:admin")
        with self.assertRaises(ValueError):
            self.repo.update_settings({"mute_after_strikes": 10, "ban_after_strikes": 3}, "web:admin")

    def test_stats_overview_aggregates_metrics_and_categories(self) -> None:
        day = "2026-01-02"
        self.repo.bump_metric(day, self.chat_id, "total_messages", 5)
        self.repo.bump_metric(day, self.chat_id, "ads_detected", 2)
        self.repo.bump_metric(day, self.chat_id, "deleted", 2)
        self._new_log(created_at="2026-01-02T10:00:00+00:00", category="promo")
        self._new_log(created_at="2026-01-02T11:00:00+00:00", category="promo")
        overview = self.repo.stats_overview([day], day)
        self.assertEqual(overview["today"]["total_messages"], 5)
        self.assertEqual(overview["today"]["ads_detected"], 2)
        self.assertEqual(overview["trend"][0]["deleted"], 2)
        self.assertEqual(overview["categories"], [{"category": "promo", "count": 2}])

    def test_stats_category_window_uses_local_timezone_boundaries(self) -> None:
        tz = load_tz("Asia/Shanghai")
        # Local Jan 1 23:30, local Jan 2 01:00, local Jan 3 00:30.
        self._new_log(created_at="2026-01-01T15:30:00+00:00", category="gambling", message_id=101)
        self._new_log(created_at="2026-01-01T17:00:00+00:00", category="promo", message_id=102)
        self._new_log(created_at="2026-01-02T16:30:00+00:00", category="other", message_id=103)
        overview = self.repo.stats_overview(["2026-01-02"], "2026-01-02", tz=tz)
        self.assertEqual(overview["categories"], [{"category": "promo", "count": 1}])

    def test_logs_are_sorted_by_event_time_not_insertion_order(self) -> None:
        newer = self._new_log(created_at=to_iso(self.now), message_id=11)
        older = self._new_log(created_at=to_iso(self.now - timedelta(hours=2)), message_id=12)
        items = self.repo.list_logs()["items"]
        self.assertEqual([item["id"] for item in items[:2]], [newer, older])

    def test_message_claim_is_exclusive_and_expires(self) -> None:
        now = self.now
        token = self.repo.claim_message(self.chat_id, 778, now=now)
        self.assertIsNotNone(token)
        self.assertIsNone(self.repo.claim_message(self.chat_id, 778, now=now + timedelta(seconds=5)))
        self.repo.release_message_claim(self.chat_id, 778, token)
        second = self.repo.claim_message(self.chat_id, 778, now=now + timedelta(seconds=6))
        self.assertIsNotNone(second)
        third = self.repo.claim_message(self.chat_id, 778, now=now + timedelta(seconds=606))
        self.assertIsNotNone(third)
        # A stale release token must not remove the newer owner's claim.
        self.repo.release_message_claim(self.chat_id, 778, second)
        self.assertIsNone(self.repo.claim_message(self.chat_id, 778, now=now + timedelta(seconds=607)))


class RestoreActionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.repo = Database(Path(self.tempdir.name) / "restore.db")
        self.env = build_env(BOT_TOKEN="123456:test-token")
        self.now = utcnow()
        self.chat_id = -100999
        self.user_id = 700
        self.repo.register_message(
            chat_id=self.chat_id, chat_title="群", chat_username=None,
            user_id=self.user_id, username="seller", display_name="卖家", now=self.now,
        )
        self.log_id = self.repo.create_log(
            {
                "created_at": to_iso(self.now), "chat_id": self.chat_id, "chat_title": "群",
                "message_id": 12, "user_id": self.user_id, "username": "seller",
                "display_name": "卖家", "actor_type": "user", "source": "text",
                "original_text": "这条不是广告", "normalized_text": "这条不是广告",
                "is_ad": 1, "score": 0.85, "threshold": 0.75, "category": "other",
                "reason": "误判", "model": "test-chat", "punishment": "mute",
            }
        )
        self.repo.apply_strike_and_pool(
            log_id=self.log_id, chat_id=self.chat_id, chat_title="群", user_id=self.user_id,
            username="seller", display_name="卖家", category="other", reason="误判",
            text="这条不是广告", score=0.85, pool_ttl_days=30, now=self.now,
        )
        self.repo.update_log(self.log_id, strike_applied=1)

    async def test_restore_reposts_lifts_mute_and_records_feedback(self) -> None:
        class FakeTelegram:
            def __init__(self) -> None:
                self.reposted: list[dict] = []
                self.lifted: list[dict] = []

            async def send_restored_message(self, log: dict) -> int:
                self.reposted.append(log)
                return 555

            async def lift_punishment(self, **kwargs: object) -> None:
                self.lifted.append(kwargs)

        fake = FakeTelegram()
        outcome = await restore_log_entry(
            self.repo, self.env, self.log_id, actor="web:admin", telegram=fake,  # type: ignore[arg-type]
        )
        self.assertEqual(len(fake.reposted), 1)
        self.assertEqual(fake.lifted[0]["punishment"], "mute")
        self.assertEqual(outcome.log["restored_message_id"], 555)
        self.assertEqual(outcome.log["restored_by"], "web:admin")
        self.assertEqual(outcome.warnings, [])
        self.assertEqual(self.repo.get_member(self.chat_id, self.user_id)["strikes"], 0)
        self.assertEqual(self.repo.get_pool_record(self.user_id)["strikes"], 0)
        with self.assertRaises(AdminActionError):
            await restore_log_entry(self.repo, self.env, self.log_id, actor="web:admin", telegram=fake)  # type: ignore[arg-type]

    async def test_concurrent_restore_only_reposts_once(self) -> None:
        class BlockingTelegram:
            def __init__(self) -> None:
                self.calls = 0
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                self.lifted: list[dict] = []

            async def send_restored_message(self, log: dict) -> int:
                self.calls += 1
                self.entered.set()
                await self.release.wait()
                return 556

            async def lift_punishment(self, **kwargs: object) -> None:
                self.lifted.append(kwargs)

        fake = BlockingTelegram()
        first = asyncio.create_task(
            restore_log_entry(self.repo, self.env, self.log_id, actor="web:first", telegram=fake)  # type: ignore[arg-type]
        )
        await asyncio.wait_for(fake.entered.wait(), 2)
        try:
            with self.assertRaises(AdminActionError) as ctx:
                await restore_log_entry(
                    self.repo, self.env, self.log_id, actor="web:second", telegram=fake  # type: ignore[arg-type]
                )
            self.assertIn("正在被其他管理员恢复", str(ctx.exception))
        finally:
            fake.release.set()
        outcome = await asyncio.wait_for(first, 2)
        self.assertEqual(fake.calls, 1)
        self.assertEqual(len(fake.lifted), 1)
        self.assertEqual(outcome.log["restored_by"], "web:first")


class BotHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.repo = Database(Path(self.tempdir.name) / "handlers.db")
        self.env = build_env(BOT_TOKEN="123456:test-token")
        self.chat = make_group(chat_id=-100500)
        self.channel = SimpleNamespace(id=-100777, type="channel", title="流量频道", username=None)
        self.fake_sender = SimpleNamespace(
            id=136817688, is_bot=True, username=None, full_name="Channel_Bot"
        )
        self.bot = FakeBot()

    def _runtime(self, ai: object | None = None) -> Runtime:
        return build_runtime(self.repo, env=self.env, ai=ai or StaticAI())

    def _context(self, runtime: Runtime) -> SimpleNamespace:
        return SimpleNamespace(
            application=SimpleNamespace(bot_data={"runtime": runtime}),
            bot=self.bot,
        )

    def _update(self, message: SimpleNamespace) -> SimpleNamespace:
        return SimpleNamespace(effective_message=message, effective_chat=self.chat)

    async def test_channel_identity_message_reaches_moderation(self) -> None:
        ai = StaticAI(AIResult(True, 0.95, "招揽广告", "promo"))
        runtime = self._runtime(ai)
        message = make_message(
            chat_id=self.chat.id,
            sender_chat=self.channel,
            from_user=self.fake_sender,
            message_id=101,
            text="频道广告 点击 @ad_channel",
        )
        await on_message(self._update(message), self._context(runtime))
        self.assertEqual(len(ai.calls), 1)
        self.assertEqual(self.bot.deleted, [{"chat_id": -100500, "message_id": 101}])
        self.assertEqual(self.bot.bans, [{"chat_id": -100500, "sender_chat_id": -100777}])
        logs = self.repo.list_logs(chat_id=-100500)
        self.assertEqual(logs["total"], 1)
        self.assertEqual(logs["items"][0]["actor_type"], "channel")
        self.assertEqual(logs["items"][0]["sender_chat_id"], -100777)

    async def test_real_bot_sender_is_not_moderated(self) -> None:
        ai = StaticAI()
        runtime = self._runtime(ai)
        message = make_message(
            chat_id=self.chat.id,
            sender_chat=None,
            from_user=SimpleNamespace(id=136817689, is_bot=True, username="helper_bot", full_name="Helper Bot"),
            message_id=102,
            text="hello @ad_channel",
        )
        await on_message(self._update(message), self._context(runtime))
        self.assertEqual(ai.calls, [])
        self.assertEqual(self.repo.list_groups(), [])
        self.assertIsNone(self.repo.get_member(self.chat.id, 136817689))

    async def test_message_edit_does_not_increment_message_count_or_totals(self) -> None:
        ai = StaticAI()
        runtime = self._runtime(ai)
        message = make_message(
            chat_id=self.chat.id,
            sender_chat=None,
            from_user=SimpleNamespace(id=501, is_bot=False, username="member", full_name="普通成员"),
            message_id=103,
            text="你好，这是一条正常消息",
        )
        await on_message(self._update(message), self._context(runtime))
        member = self.repo.get_member(self.chat.id, 501)
        self.assertIsNotNone(member)
        self.assertEqual(member["message_count"], 1)
        message.edit_date = utcnow()
        await on_message(self._update(message), self._context(runtime))
        member = self.repo.get_member(self.chat.id, 501)
        self.assertEqual(member["message_count"], 1)
        today = day_key(utcnow(), runtime.tz)
        overview = self.repo.stats_overview([today], today, chat_id=self.chat.id, tz=runtime.tz)
        self.assertEqual(overview["today"]["total_messages"], 1)

    async def test_concurrent_edit_while_ai_is_running_only_strikes_once(self) -> None:
        ai = BlockingAI()
        runtime = self._runtime(ai)
        message = make_message(
            chat_id=self.chat.id,
            sender_chat=None,
            from_user=SimpleNamespace(id=502, is_bot=False, username="seller", full_name="卖家"),
            message_id=104,
            text="加我飞机号，低价广告位",
        )
        first = asyncio.create_task(on_message(self._update(message), self._context(runtime)))
        try:
            await asyncio.wait_for(ai.entered.wait(), 2)
            message.edit_date = utcnow()
            await on_message(self._update(message), self._context(runtime))
            self.assertEqual(ai.calls, 1)
        finally:
            ai.release.set()
        await asyncio.wait_for(first, 2)
        self.assertEqual(ai.calls, 1)
        logs = self.repo.list_logs(chat_id=self.chat.id)
        self.assertEqual(logs["total"], 1)
        member = self.repo.get_member(self.chat.id, 502)
        self.assertEqual(member["strikes"], 1)
        self.assertEqual(self.bot.deleted, [{"chat_id": -100500, "message_id": 104}])

    async def test_join_request_records_group_before_whitelist_and_pool_checks(self) -> None:
        self.repo.update_settings({"ai_enabled": False}, "test")
        runtime = self._runtime()
        join_chat = make_group(chat_id=-100501, title="申请入群测试群")
        user = SimpleNamespace(id=503, is_bot=False, username="applicant", full_name="申请人")
        update = SimpleNamespace(
            chat_join_request=SimpleNamespace(chat=join_chat, user=user, bio="")
        )
        await on_join_request(update, self._context(runtime))
        groups = self.repo.list_groups()
        self.assertEqual([g["chat_id"] for g in groups], [-100501])
        self.assertEqual(groups[0]["title"], "申请入群测试群")

    async def test_hidden_text_link_entity_is_inspected(self) -> None:
        ai = StaticAI(AIResult(True, 0.92, "隐藏外链广告", "promo"))
        runtime = self._runtime(ai)
        old_joined = utcnow() - timedelta(days=30)
        self.repo.record_member_join(
            chat_id=self.chat.id, chat_title=self.chat.title, chat_username=self.chat.username,
            user_id=504, username="veteran", display_name="老成员", joined_at=old_joined,
        )
        for _ in range(10):
            self.repo.register_message(
                chat_id=self.chat.id, chat_title=self.chat.title, chat_username=self.chat.username,
                user_id=504, username="veteran", display_name="老成员", now=utcnow(),
            )
        message = make_message(
            chat_id=self.chat.id,
            sender_chat=None,
            from_user=SimpleNamespace(id=504, is_bot=False, username="veteran", full_name="老成员"),
            message_id=105,
            text="点我查看详情",
        )
        message.entities = [SimpleNamespace(type="text_link", url="https://scam.example.com/ad")]
        await on_message(self._update(message), self._context(runtime))
        self.assertEqual(len(ai.calls), 1)
        self.assertIn("https://scam.example.com/ad", ai.calls[0][0])
        self.assertEqual(self.bot.deleted, [{"chat_id": -100500, "message_id": 105}])
        logs = self.repo.list_logs(chat_id=self.chat.id)
        self.assertEqual(logs["total"], 1)
        self.assertEqual(logs["items"][0]["original_text"], "点我查看详情")


if __name__ == "__main__":
    unittest.main()
