from unittest import IsolatedAsyncioTestCase

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.contracts.product import ProductCreateContract, ProductUpdateContract
from app.models.product import Base, StockRelease, StockReservation
from app.repositories.product_repository import ProductRepository
from app.services.product_service import ProductService
from app.utils.errors import ConflictError, NotFoundError


class StockReservationTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            product = await service.create_product(
                ProductCreateContract(name="Item", sku="sku", price=1, stock=10)
            )
            self.product_id = product.id

    async def test_reservation_rejects_inactive_product_until_reactivated(self):
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            await service.update_product(self.product_id, ProductUpdateContract(is_active=False))

        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            with self.assertRaisesRegex(ConflictError, "is inactive"):
                await service.decrement_stock(self.product_id, 1)
            self.assertEqual((await service.get_stock(self.product_id)).stock, 10)
            await service.update_product(self.product_id, ProductUpdateContract(is_active=True))
            self.assertEqual((await service.decrement_stock(self.product_id, 1)).stock, 9)

    async def test_reservation_still_reports_missing_product_and_insufficient_stock(self):
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            with self.assertRaises(NotFoundError):
                await service.decrement_stock("missing", 1)
            with self.assertRaisesRegex(ConflictError, "Insufficient stock"):
                await service.decrement_stock(self.product_id, 11)

    async def test_replay_and_release_after_reservation_commit(self):
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            await service.reserve_stock(self.product_id, 3, "order")
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            self.assertEqual((await service.reserve_stock(self.product_id, 3, "order")).stock, 7)
            await service.release_reservation(self.product_id, 3, "order")
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            await service.release_reservation(self.product_id, 3, "order")
            with self.assertRaises(ConflictError):
                await service.reserve_stock(self.product_id, 3, "order")
            self.assertEqual((await service.get_stock(self.product_id)).stock, 10)

    async def test_release_before_reservation_blocks_late_decrement(self):
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            await service.release_reservation(self.product_id, 3, "order")
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            with self.assertRaises(ConflictError):
                await service.reserve_stock(self.product_id, 3, "order")
            self.assertEqual((await service.get_stock(self.product_id)).stock, 10)

    async def test_legacy_and_guarded_release_credit_tracked_reservation_only_once(self):
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            await service.reserve_stock(self.product_id, 2, "order")
            self.assertEqual((await service.increment_stock(self.product_id, 2, "order")).stock, 10)
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            await service.release_reservation(self.product_id, 2, "order")
            self.assertEqual((await service.get_stock(self.product_id)).stock, 10)
            self.assertFalse((await session.get(StockReservation, "order")).reserved)
            self.assertEqual((await service.increment_stock(self.product_id, 2, "order")).stock, 10)

    async def test_guarded_release_reconciles_credit_already_written_by_old_worker(self):
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            await service.reserve_stock(self.product_id, 2, "order")
            # Reproduce a legacy credit written without clearing its reservation.
            session.add(StockRelease(order_id="order", product_id=self.product_id, quantity=2))
            await service.update_product(self.product_id, ProductUpdateContract(stock=10))
        async with self.sessions() as session:
            service = ProductService(ProductRepository(session))
            await service.release_reservation(self.product_id, 2, "order")
            self.assertEqual((await service.get_stock(self.product_id)).stock, 10)
            self.assertFalse((await session.get(StockReservation, "order")).reserved)
