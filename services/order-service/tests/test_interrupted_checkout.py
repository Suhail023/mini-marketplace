import asyncio
from datetime import timedelta
from decimal import Decimal
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.clients import CircuitBreaker, PaymentClient, PaymentResult, ProductClient, ProductInfo
from app.contracts.order import CreateOrderRequest
from app.models import Base, Order
from app.publisher import OutboxPublisher
from app.recovery import recover_batch
from app.repositories.order_repository import OrderRepository
from app.repositories.outbox_repository import OutboxRepository
from app.services.order_service import OrderService
from app.utils.errors import ServiceUnavailableError


class InterruptedCheckoutTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.request = CreateOrderRequest(product_id="item", quantity=2, idempotency_key="checkout")

    async def test_stock_timeout_after_deduction_dispatches_guarded_release(self):
        product = ProductClient("http://product", 1)
        payment = AsyncMock()
        reservations = {}
        stock = 10

        async def stock_request(method, path, *, headers, json):
            nonlocal stock
            order_id, quantity = json["order_id"], json["quantity"]
            if path.endswith("/stock/reservations"):
                reservations[order_id] = quantity
                stock -= quantity
                raise httpx.ReadTimeout("reservation committed before response was lost")
            self.assertTrue(path.endswith("/stock/reservations/release"))
            stock += reservations.pop(order_id, 0)
            return {}

        with (
            patch.object(product, "get_product", return_value=ProductInfo("item", Decimal("10"))),
            patch.object(product, "_request", side_effect=stock_request),
            patch("app.clients._internal_headers", return_value={}),
            patch("app.publisher.db.session", self.sessions),
            patch("app.publisher.get_product_client", return_value=product),
        ):
            async with self.sessions() as session:
                with self.assertRaises(ServiceUnavailableError):
                    await OrderService(OrderRepository(session), product, payment).create_order(
                        self.request, "user"
                    )
            self.assertEqual(stock, 8)
            async with self.sessions() as session:
                repository = OrderRepository(session)
                order = await repository.get_by_idempotency_key("user", "checkout")
                self.assertEqual(order.status, "failed")
                (release,) = await OutboxRepository(session).get_pending_releases()
                self.assertEqual(release.aggregate_id, order.id)
            await OutboxPublisher().release_pending_stock()
            self.assertEqual(stock, 10)
            async with self.sessions() as session:
                self.assertEqual(await OutboxRepository(session).get_pending_releases(), [])
        payment.charge.assert_not_awaited()

    async def interrupt_payment_after_commit(self, product, payment):
        committed = asyncio.Event()
        payments = {}

        async def post_charge(payload):
            key = payload["idempotency_key"]
            if key in payments:
                return payments[key]
            payments[key] = {"id": "payment", "status": "succeeded"}
            committed.set()
            await asyncio.Future()

        payment._post_charge = AsyncMock(side_effect=post_charge)
        async with self.sessions() as session:
            task = asyncio.create_task(
                OrderService(OrderRepository(session), product, payment).create_order(
                    self.request, "user"
                )
            )
            try:
                await asyncio.wait_for(committed.wait(), timeout=2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        async with self.sessions() as session:
            order = await OrderRepository(session).get_by_idempotency_key("user", "checkout")
            self.assertEqual(order.status, "payment_unknown")
            self.assertEqual(list(payments), [f"payment-{order.id}"])
            return order.id

    async def test_same_key_retry_recovers_cancelled_payment(self):
        product = AsyncMock()
        product.get_product.return_value = ProductInfo("item", Decimal("10"))
        payment = PaymentClient("http://payment", 1, CircuitBreaker())
        order_id = await self.interrupt_payment_after_commit(product, payment)
        async with self.sessions() as session:
            order = await OrderService(OrderRepository(session), product, payment).create_order(
                self.request, "user"
            )
            self.assertEqual(
                (order.id, order.status, order.payment_id), (order_id, "confirmed", "payment")
            )
        product.reserve_stock.assert_awaited_once_with("item", 2, order_id)
        self.assertEqual(
            payment._post_charge.await_args_list[0], payment._post_charge.await_args_list[1]
        )

    async def test_background_recovery_finishes_interrupted_payment_without_customer_retry(self):
        product = AsyncMock()
        product.get_product.return_value = ProductInfo("item", Decimal("10"))
        payment = PaymentClient("http://payment", 1, CircuitBreaker())
        order_id = await self.interrupt_payment_after_commit(product, payment)
        with (
            patch("app.recovery.db.session", self.sessions),
            patch("app.recovery.get_product_client", return_value=product),
            patch("app.recovery.get_payment_client", return_value=payment),
            patch("app.recovery.RECOVERY_GRACE", -timedelta(seconds=1)),
        ):
            await recover_batch("")
            await recover_batch("")
        async with self.sessions() as session:
            order = await session.get(Order, order_id)
            self.assertEqual((order.status, order.payment_id), ("confirmed", "payment"))
            self.assertEqual(len(await OutboxRepository(session).get_unpublished()), 1)
        product.reserve_stock.assert_awaited_once()
        self.assertEqual(payment._post_charge.await_count, 2)

    async def test_legacy_pending_only_reconciles_existing_payment(self):
        product = AsyncMock()
        payment = AsyncMock()
        payment.find_order_payment.side_effect = [None, PaymentResult("payment", "succeeded")]
        async with self.sessions() as session:
            await OrderRepository(session).create(
                {
                    "id": "legacy",
                    "user_id": "user",
                    "product_id": "item",
                    "quantity": 2,
                    "total_amount": Decimal("20"),
                    "idempotency_key": "checkout",
                },
                card_last_four=None,
            )
        async with self.sessions() as session:
            service = OrderService(OrderRepository(session), product, payment)
            self.assertEqual((await service.create_order(self.request, "user")).status, "pending")
            result = await service.create_order(self.request, "user")
            self.assertEqual((result.status, result.payment_id), ("confirmed", "payment"))
        product.reserve_stock.assert_not_awaited()
        payment.charge.assert_not_awaited()

    async def check_payment_validation_rejection(self, recorded_payment, expected_status):
        product = AsyncMock()
        product.get_product.return_value = ProductInfo("item", Decimal("10"))
        payment = PaymentClient("http://payment", 1, CircuitBreaker())
        rejected = httpx.Response(
            422, request=httpx.Request("POST", "http://payment/internal/payments/charge")
        )
        with self.assertRaises(httpx.HTTPStatusError) as rejection:
            rejected.raise_for_status()
        with (
            patch.object(payment, "_post_charge", side_effect=rejection.exception) as post,
            patch.object(payment, "find_order_payment", return_value=recorded_payment) as lookup,
        ):
            async with self.sessions() as session:
                service = OrderService(OrderRepository(session), product, payment)
                result = await service.create_order(self.request, "user")
                self.assertEqual(result.status, expected_status)
            async with self.sessions() as session:
                service = OrderService(OrderRepository(session), product, payment)
                self.assertEqual(
                    (await service.create_order(self.request, "user")).status, expected_status
                )
                releases = await OutboxRepository(session).get_pending_releases()
                if expected_status == "failed":
                    (release,) = releases
                    self.assertTrue(json.loads(release.payload)["release_reservation"])
                else:
                    self.assertEqual(releases, [])
            post.assert_awaited_once()
            lookup.assert_awaited_once_with(result.id)
        product.reserve_stock.assert_awaited_once()

    async def test_payment_validation_rejection_fails_order_and_releases_stock(self):
        await self.check_payment_validation_rejection(None, "failed")

    async def test_recorded_payment_takes_precedence_over_later_validation_rejection(self):
        await self.check_payment_validation_rejection(
            PaymentResult("payment", "succeeded"), "confirmed"
        )

    async def test_legacy_payment_unknown_decline_dispatches_legacy_release(self):
        product = AsyncMock()
        payment = AsyncMock()
        payment.charge.return_value = PaymentResult("payment", "failed")
        async with self.sessions() as session:
            await OrderRepository(session).create(
                {
                    "id": "legacy",
                    "user_id": "user",
                    "product_id": "item",
                    "quantity": 2,
                    "total_amount": Decimal("20"),
                    "status": "payment_unknown",
                    "idempotency_key": "checkout",
                },
                card_last_four=None,
            )
        async with self.sessions() as session:
            service = OrderService(OrderRepository(session), product, payment)
            self.assertEqual((await service.create_order(self.request, "user")).status, "failed")
        with (
            patch("app.publisher.db.session", self.sessions),
            patch("app.publisher.get_product_client", return_value=product),
        ):
            await OutboxPublisher().release_pending_stock()
        product.release_stock.assert_awaited_once_with("item", 2, "legacy")
        product.release_reservation.assert_not_awaited()
