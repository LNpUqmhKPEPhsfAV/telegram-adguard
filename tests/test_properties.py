from __future__ import annotations

import json
import math
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from hypothesis import given, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule, run_state_machine_as_test

from app.ai import AIResponseError, parse_ai_content
from app.config import EnvConfig, validate_bot_token
from app.normalize import compact_text, emoji_stats, normalize_for_match, normalize_text
from app.prefilter import evaluate_prefilter
from app.storage import Database
from app.utils import to_iso, truncate


class NormalizationProperties(unittest.TestCase):
    @given(st.text(max_size=80))
    @settings(max_examples=350, deadline=None)
    def test_normalize_text_is_idempotent(self, raw: str) -> None:
        once = normalize_text(raw)
        self.assertEqual(normalize_text(once), once)

    @given(st.text(max_size=80))
    @settings(max_examples=300, deadline=None)
    def test_matching_normalization_is_idempotent(self, raw: str) -> None:
        normalized = normalize_text(raw)
        once = normalize_for_match(normalized)
        self.assertEqual(normalize_for_match(once), once)

    @given(st.text(max_size=80))
    @settings(max_examples=300, deadline=None)
    def test_compaction_and_emoji_stats_are_stable(self, raw: str) -> None:
        normalized = normalize_text(raw)
        compact = compact_text(normalized)
        self.assertEqual(compact_text(normalized), compact)
        self.assertTrue(all(char.isalnum() for char in compact))
        count, ratio = emoji_stats(normalized)
        visible = sum(not char.isspace() for char in normalized)
        self.assertGreaterEqual(count, 0)
        self.assertLessEqual(count, visible)
        self.assertGreaterEqual(ratio, 0.0)
        self.assertLessEqual(ratio, 1.0)
        self.assertEqual(ratio == 0.0, count == 0)


class PrefilterProperties(unittest.TestCase):
    @given(
        st.text(max_size=50),
        st.booleans(),
        st.booleans(),
        st.booleans(),
    )
    @settings(max_examples=300, deadline=None)
    def test_soundness_shortcuts_and_risk_floor(
        self, raw: str, strict: bool, force: bool, enabled: bool
    ) -> None:
        normalized = normalize_text(raw)
        result = evaluate_prefilter(raw, strict=strict, force=force, enabled=enabled)
        self.assertEqual(result.strict, strict)
        self.assertGreaterEqual(result.risk, 0)

        if not normalized.strip():
            self.assertFalse(result.suspicious)
            self.assertEqual(result.risk, 0)
            return

        if not enabled:
            self.assertTrue(result.suspicious)
            self.assertEqual(result.risk, 99)
            return

        if strict:
            # Only a harmless greeting without promotion may bypass strict routing.
            if not result.safe_greeting:
                self.assertTrue(result.suspicious)
        elif not force:
            # Outside strict/forced routing, only accumulated risk >= 2 can reach AI.
            self.assertEqual(result.suspicious, result.risk >= 2)


class AIResponseProperties(unittest.TestCase):
    @staticmethod
    def _payload(score: object) -> str:
        return json.dumps(
            {
                "is_ad": True,
                "score": score,
                "reason": "广告",
                "category": "other",
            },
            ensure_ascii=False,
        )

    @given(
        st.one_of(
            st.integers(),
            st.floats(allow_nan=False, allow_infinity=False),
            st.text(max_size=12),
        )
    )
    @settings(max_examples=350, deadline=None)
    def test_accepted_scores_are_finite_probabilities(self, score: object) -> None:
        try:
            result = parse_ai_content(self._payload(score))
        except AIResponseError:
            return
        self.assertTrue(math.isfinite(result.score))
        self.assertGreaterEqual(result.score, 0.0)
        self.assertLessEqual(result.score, 1.0)

    @given(
        st.sampled_from(
            [
                float("inf"),
                float("-inf"),
                "Infinity",
                "1e999",
                10**400,
                -(10**400),
            ]
        )
    )
    @settings(max_examples=6, deadline=None)
    def test_non_finite_ai_scores_are_rejected(self, score: object) -> None:
        with self.assertRaises(AIResponseError):
            parse_ai_content(self._payload(score))


class TruncateProperties(unittest.TestCase):
    @given(st.text(max_size=300), st.integers(min_value=0, max_value=200), st.text(max_size=5))
    @settings(max_examples=300, deadline=None)
    def test_output_never_exceeds_limit(self, text: str, limit: int, suffix: str) -> None:
        result = truncate(text, limit, suffix)
        self.assertLessEqual(len(result), limit)
        if len(text) <= limit:
            self.assertEqual(result, text)

    def test_negative_limit_returns_empty_string(self) -> None:
        self.assertEqual(truncate("正文", -1), "")


class InputValidationProperties(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            cls.base_env = EnvConfig.from_env(dotenv=False)

    @given(st.text(max_size=30))
    @settings(max_examples=300, deadline=None)
    def test_env_bot_state_agrees_with_webui_validator(self, token: str) -> None:
        env = replace(self.base_env, bot_token=token)
        try:
            validate_bot_token(token)
        except ValueError:
            self.assertFalse(env.bot_configured)
            with self.assertRaises(ValueError):
                env.validate_for_bot()
        else:
            self.assertTrue(env.bot_configured)
            env.validate_for_bot()

    def test_bot_tokens_use_an_ascii_numeric_bot_id_and_visible_secret(self) -> None:
        for token in ("123:abc", "123456:AA_valid-token", "  42:Aa-_09  "):
            with self.subTest(token=token):
                self.assertEqual(validate_bot_token(token), token.strip())
        for token in ("١٢٣:abc", "１２３:abc", "1:🙂", "1:a:b", "1:abc def"):
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    validate_bot_token(token)


class PaginationProperties(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Database(Path(tmp.name) / "pagination.db")
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for index in range(17):
            user_id = 100 + index
            stamp = self.now + timedelta(seconds=index)
            self.repo.create_log(
                {
                    "created_at": to_iso(stamp),
                    "chat_id": -10001,
                    "message_id": index + 1,
                    "user_id": user_id,
                    "source": "text",
                    "original_text": f"广告 {index}",
                    "is_ad": 1,
                    "strike_applied": 0,
                }
            )
            self.repo.add_audit("property-test", "property.audit", str(index), "x")
            self.repo.add_whitelist(
                chat_id=-10001,
                user_id=user_id,
                username=f"user{index}",
                reason="property test",
                added_by="property-test",
                expires_at=stamp + timedelta(days=7),
            )
            self.repo.create_ticket(
                user_id=user_id,
                username=f"user{index}",
                display_name=f"User {index}",
                chat_id=-10001,
                subject=f"ticket {index}",
                body="x",
                auto_ai_review=False,
                now=stamp,
            )
            self.repo.record_ad_hit(
                log_id=index + 1,
                user_id=user_id,
                chat_id=-10001,
                chat_title="test",
                username=f"user{index}",
                display_name=f"User {index}",
                category="other",
                reason="ad",
                text="ad",
                score=0.9,
                pool_ttl_days=30,
                now=stamp,
            )

    def test_out_of_range_page_is_clamped_before_selecting_rows(self) -> None:
        # Every repository list endpoint shares this rule: a requested page outside
        # [1, pages] is normalized to a real page, and items belong to the returned page.
        names = {
            "list_logs": ("id", 100),
            "list_audit": ("id", 200),
            "list_whitelist": ("id", 100),
            "list_tickets": ("id", 100),
            "list_pool": ("user_id", 100),
        }
        snapshots: dict[str, list[int]] = {}
        for name in names:
            page = getattr(self.repo, name)(page=1, page_size=100)
            identity_key = names[name][0]
            snapshots[name] = [row[identity_key] for row in page["items"]]
            self.assertGreater(len(page["items"]), 0)

        @given(
            st.one_of(st.sampled_from([0, 1, 2, 99, 1000]), st.integers(min_value=-3, max_value=25)),
            st.sampled_from([1, 2, 5, 7, 16, 17, 18, 100, 101, 1000]),
        )
        @settings(max_examples=50, deadline=None)
        def check(requested_page: int, requested_size: int) -> None:
            for name, (identity_key, max_size) in names.items():
                with self.subTest(method=name, page=requested_page, page_size=requested_size):
                    result = getattr(self.repo, name)(
                        page=requested_page, page_size=requested_size
                    )
                    ids = snapshots[name]
                    total = len(ids)
                    size = min(max(requested_size, 1), max_size)
                    pages = max(1, (total + size - 1) // size)
                    expected_page = min(max(requested_page, 1), pages)
                    expected_items = ids[(expected_page - 1) * size : expected_page * size]
                    self.assertEqual(result["total"], total)
                    self.assertEqual(result["page_size"], size)
                    self.assertEqual(result["pages"], pages)
                    self.assertEqual(result["page"], expected_page)
                    self.assertEqual(
                        [row[identity_key] for row in result["items"]], expected_items
                    )

        check()


class StrikeRestoreStateMachine(RuleBasedStateMachine):
    CHAT_ID = -10002
    USERS = (11, 22)
    START = datetime(2026, 2, 1, tzinfo=timezone.utc)

    def __init__(self) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Database(Path(self._tmp.name) / "stateful.db")
        self.sequence = 0
        self.applied = {user: 0 for user in self.USERS}
        self.restored = {user: 0 for user in self.USERS}
        self.pending = {user: [] for user in self.USERS}
        for user in self.USERS:
            self.repo.register_message(
                chat_id=self.CHAT_ID,
                chat_title="状态机测试群",
                chat_username="state_test",
                user_id=user,
                username=f"u{user}",
                display_name=f"U{user}",
                now=self.START,
            )

    def teardown(self) -> None:
        self._tmp.cleanup()
        super().teardown()

    def _assert_user_state(self, user: int) -> None:
        expected = self.applied[user] - self.restored[user]
        assert expected >= 0
        member = self.repo.get_member(self.CHAT_ID, user)
        assert member is not None and member["strikes"] == expected
        pool = self.repo.get_pool_record(user)
        assert pool is not None
        assert pool["strikes"] == expected
        assert pool["sample_count"] == expected
        hit = self.repo.pool_hit(user, self.START + timedelta(days=1))
        assert (hit is not None) == (expected > 0)
        samples = self.repo.get_samples(user, limit=100)
        assert len(samples) == self.applied[user]
        assert sum(sample["is_false_positive"] for sample in samples) == self.restored[user]
        with self.repo._reader() as conn:
            feedback = conn.execute(
                "SELECT COUNT(*) FROM feedback_samples WHERE user_id=?", (user,)
            ).fetchone()[0]
        assert feedback == self.restored[user]

    @rule(user=st.sampled_from(USERS))
    def add_ad_strike(self, user: int) -> None:
        self.sequence += 1
        now = self.START + timedelta(seconds=self.sequence)
        log_id = self.repo.create_log(
            {
                "created_at": to_iso(now),
                "chat_id": self.CHAT_ID,
                "message_id": self.sequence,
                "user_id": user,
                "source": "text",
                "original_text": "广告原文",
                "is_ad": 1,
                "score": 0.95,
                "threshold": 0.75,
                "punishment": "mute",
                "strike_applied": 0,
            }
        )
        before = self.applied[user] - self.restored[user]
        outcome = self.repo.apply_strike_and_pool(
            log_id=log_id,
            chat_id=self.CHAT_ID,
            chat_title="状态机测试群",
            user_id=user,
            username=f"u{user}",
            display_name=f"U{user}",
            category="other",
            reason="property-generated ad",
            text="广告原文",
            score=0.95,
            pool_ttl_days=30,
            now=now,
        )
        assert outcome == {"member_strikes": before + 1, "pool_strikes": before + 1}
        self.repo.update_log(log_id, strike_applied=1)
        self.applied[user] += 1
        self.pending[user].append(log_id)
        self._assert_user_state(user)

    @rule(user=st.sampled_from(USERS))
    def restore_latest(self, user: int) -> None:
        if not self.pending[user]:
            return
        log_id = self.pending[user].pop()
        before = self.applied[user] - self.restored[user]
        assert before > 0
        restored = self.repo.mark_restored(
            log_id,
            actor="admin",
            restored_message_id=9000 + log_id,
            feedback_text=f"误杀样本 {log_id}",
            note="state-machine property",
        )
        assert restored is not None and restored["restored_at"]
        self.restored[user] += 1
        self._assert_user_state(user)
        # Reporting the same restore twice must not roll back counters twice.
        again = self.repo.mark_restored(
            log_id,
            actor="admin",
            restored_message_id=9000 + log_id,
            feedback_text=f"误杀样本 {log_id}",
            note="state-machine property",
        )
        assert again is None
        self._assert_user_state(user)


class DatabaseStateMachineTests(unittest.TestCase):
    def test_strikes_pool_and_restore_are_idempotent(self) -> None:
        run_state_machine_as_test(
            StrikeRestoreStateMachine,
            settings=settings(max_examples=25, stateful_step_count=20, deadline=None),
        )
