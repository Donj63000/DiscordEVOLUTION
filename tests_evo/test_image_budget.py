import asyncio
import copy
from dataclasses import replace
from datetime import datetime, timezone
import unittest

from tests_evo.budget_helpers import create_budget
from tests_evo.helpers import config
from utils.evo_budget import Budget, BudgetLimitError, quote, validate_snapshot
from utils.evo_config import EvoError
from utils.evo_image_config import ImageConfig
from utils.evo_image_pricing import quote_image


class ImageBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = ImageConfig()
        self.now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        self.config = config(daily_nano=1_500_000_000, user_daily_calls=10)
        self.budget = await create_budget(self.config, clock=lambda: self.now)
        self.console = self.budget.store.bot.console

    async def asyncTearDown(self):
        self.console.write_error = self.console.commit_error = None
        await self.budget.close()

    async def reserve(self, request="image", user="member", settings=None, maximum=None):
        settings = settings or self.settings
        maximum = settings.request_nano if maximum is None else maximum
        return await self.budget.reserve_image(request, user, maximum, settings)

    async def test_image_settlement_keeps_modality_and_shared_counters(self):
        text = await self.budget.reserve("question", "member", 10_000_000)
        await self.budget.settle(text, 1000, 100)
        image = await self.reserve()
        await self.budget.mark_submitted(image)
        await self.budget.settle_image(image, 1000, 2000, 3000)
        status = await self.budget.status()
        expected = quote_image(1000, 2000, 3000, model=self.settings.model)
        self.assertEqual(status["used_nano"], expected + quote(1000, 100))
        self.assertEqual(status["image_used_nano"], expected)
        self.assertEqual(status["calls"], 2)
        self.assertEqual(status["image_calls"], 1)
        self.assertEqual(status["image_day_calls"], 1)
        self.assertEqual(status["image_day_nano"], expected)
        self.assertEqual(status["pending_nano"], 0)
        payload = await self.budget.store.load()
        record = payload["reservations"][image]
        self.assertEqual(record["input_tokens"], 3000)
        self.assertEqual(record["image_input_tokens"], 2000)
        validate_snapshot(payload, self.config.guild_id)

    async def test_images_have_their_own_request_limit(self):
        self.assertGreater(self.settings.request_nano, self.config.request_nano)
        await self.reserve()
        with self.assertRaises(EvoError):
            await self.budget.reserve("text", "member", self.settings.request_nano)
        with self.assertRaises(EvoError):
            await self.reserve("too-large", maximum=self.settings.request_nano + 1)

    async def test_disabled_images_cannot_reserve(self):
        with self.assertRaises(EvoError):
            await self.reserve(settings=replace(self.settings, enabled=False))
        self.assertEqual((await self.budget.status())["calls"], 0)

    async def test_concurrent_images_cannot_overdraw_shared_daily_budget(self):
        self.budget.config = replace(self.config, daily_nano=750_000_000)
        results = await asyncio.gather(self.reserve("one"), self.reserve("two"), return_exceptions=True)
        self.assertEqual(sum(isinstance(value, str) for value in results), 1)
        self.assertEqual(sum(isinstance(value, BudgetLimitError) for value in results), 1)
        self.assertEqual((await self.budget.status())["used_nano"], self.settings.request_nano)

    async def test_images_cannot_overdraw_shared_monthly_budget(self):
        self.budget.config = replace(self.config, monthly_nano=600_000_000)
        await self.reserve("one")
        with self.assertRaises(BudgetLimitError):
            await self.reserve("two")

    async def test_image_quota_is_separate_per_member_and_survives_restart(self):
        settings = replace(self.settings, user_daily_calls=1)
        image = await self.reserve(settings=settings)
        await self.budget.settle_image(image, 100, 0, 100)
        other = Budget(self.config, self.budget.store, clock=lambda: self.now)
        await other.open()
        with self.assertRaises(BudgetLimitError):
            await other.reserve_image("second", "member", settings.request_nano, settings)
        await other.reserve_image("different", "other", settings.request_nano, settings)
        self.now = datetime(2026, 12, 11, tzinfo=timezone.utc)
        await other.reserve_image("tomorrow", "member", settings.request_nano, settings)
        await other.close()

    async def test_text_usage_consumes_global_quota_for_image_requests(self):
        self.budget.config = replace(self.config, user_daily_calls=1)
        await self.budget.reserve("text", "member", 1000)
        with self.assertRaises(BudgetLimitError):
            await self.reserve()

    async def test_text_calls_do_not_consume_dedicated_image_quota(self):
        await self.budget.reserve("question", "member", 1000)
        await self.reserve(settings=replace(self.settings, user_daily_calls=1))

    async def test_pending_image_cannot_be_resubmitted_after_restart(self):
        identifier = await self.reserve()
        other = Budget(self.config, self.budget.store, clock=lambda: self.now)
        await other.open()
        self.assertEqual((await other.status())["image_pending_nano"], self.settings.request_nano)
        with self.assertRaises(EvoError):
            await other.mark_submitted(identifier)
        with self.assertRaises(EvoError):
            await other.release_unsubmitted(identifier)
        with self.assertRaises(EvoError):
            await other.reserve_image("image", "member", self.settings.request_nano, self.settings)
        await other.close()

    async def test_unsubmitted_image_refunds_shared_and_image_quota(self):
        settings = replace(self.settings, user_daily_calls=1)
        identifier = await self.reserve(settings=settings)
        self.assertEqual(await self.budget.release_unsubmitted(identifier), settings.request_nano)
        self.assertEqual((await self.budget.status())["image_calls"], 0)
        await self.reserve("replacement", settings=settings)

    async def test_submitted_image_keeps_reserve_until_usage_known(self):
        identifier = await self.reserve()
        await self.budget.mark_submitted(identifier)
        with self.assertRaises(EvoError):
            await self.budget.release_unsubmitted(identifier)
        self.assertEqual((await self.budget.status())["pending_nano"], self.settings.request_nano)

    async def test_missing_image_usage_cannot_be_refunded(self):
        identifier = await self.reserve()
        with self.assertRaises(EvoError):
            await self.budget.settle_image(identifier, None, 100, 100)
        with self.assertRaises(EvoError):
            await self.budget.release_unsubmitted(identifier)
        self.assertEqual((await self.budget.status())["image_pending_nano"], self.settings.request_nano)

    async def test_text_settlement_cannot_settle_image_reservation(self):
        identifier = await self.reserve()
        with self.assertRaises(EvoError):
            await self.budget.settle(identifier, 100, 100)
        self.assertEqual((await self.budget.status())["image_pending_nano"], self.settings.request_nano)

    async def test_image_settlement_cannot_settle_text_reservation(self):
        identifier = await self.budget.reserve("text", "member", 10_000_000)
        with self.assertRaises(EvoError):
            await self.budget.settle_image(identifier, 100, 100, 100)
        self.assertEqual((await self.budget.status())["pending_nano"], 10_000_000)

    async def test_image_settlement_is_idempotent_and_rejects_conflicting_usage(self):
        identifier = await self.reserve()
        await self.budget.settle_image(identifier, 100, 200, 300)
        before = await self.budget.status()
        await self.budget.settle_image(identifier, 100, 200, 300)
        self.assertEqual(await self.budget.status(), before)
        with self.assertRaises(EvoError):
            await self.budget.settle_image(identifier, 100, 201, 300)
        self.assertEqual(await self.budget.status(), before)

    async def test_image_anomaly_is_accounted_and_blocks_shared_budget(self):
        identifier = await self.reserve(maximum=1000)
        with self.assertRaises(EvoError):
            await self.budget.settle_image(identifier, 100, 200, 300)
        status = await self.budget.status()
        self.assertTrue(status["blocked"])
        self.assertEqual(status["image_used_nano"], quote_image(100, 200, 300, model=self.settings.model))
        with self.assertRaises(BudgetLimitError):
            await self.budget.reserve("text", "member", 1000)

    async def test_image_anomaly_survives_failed_budget_save(self):
        identifier = await self.reserve(maximum=1000)
        self.console.write_error = RuntimeError("offline")
        with self.assertRaises(EvoError):
            await self.budget.settle_image(identifier, 100, 200, 300)
        self.console.write_error = None
        self.budget.invalidate()
        status = await self.budget.status()
        self.assertTrue(status["blocked"])
        self.assertEqual(status["image_used_nano"], quote_image(100, 200, 300, model=self.settings.model))
        validate_snapshot(await self.budget.store.load(), self.config.guild_id)

    async def test_image_save_timeout_after_commit_reconciles_usage(self):
        identifier = await self.reserve()
        self.console.commit_error = TimeoutError()
        with self.assertRaises(EvoError):
            await self.budget.settle_image(identifier, 100, 200, 300)
        self.console.commit_error = None
        status = await self.budget.status()
        self.assertFalse(status["blocked"])
        self.assertEqual(status["image_used_nano"], quote_image(100, 200, 300, model=self.settings.model))

    async def test_snapshot_rejects_image_price_or_modality_tampering(self):
        identifier = await self.reserve()
        await self.budget.settle_image(identifier, 100, 200, 300)
        original = await self.budget.store.load()
        for field, value in (("image_input_tokens", 100), ("image_input_tokens", 301),
                             ("model", "gpt-6.2-sol"), ("web_calls", 1), ("charged", 0)):
            with self.subTest(field=field, value=value):
                candidate = copy.deepcopy(original)
                candidate["reservations"][identifier][field] = value
                with self.assertRaises(EvoError):
                    validate_snapshot(candidate, self.config.guild_id)

    async def test_month_rollover_keeps_image_cost_in_original_period(self):
        identifier = await self.reserve()
        self.now = datetime(2027, 1, 1, tzinfo=timezone.utc)
        await self.budget.settle_image(identifier, 100, 200, 300)
        self.assertEqual((await self.budget.status())["image_used_nano"], 0)
        self.now = datetime(2026, 12, 31, tzinfo=timezone.utc)
        status = await self.budget.status()
        self.assertEqual(status["image_used_nano"], quote_image(100, 200, 300, model=self.settings.model))
        self.assertEqual(status["image_day_calls"], 0)
