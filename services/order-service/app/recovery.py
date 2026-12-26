"""Resume unfinished checkouts after a request or process is interrupted."""

import asyncio
from datetime import UTC, datetime, timedelta

from app.database import db
from app.dependencies import get_payment_client, get_product_client
from app.repositories.order_repository import OrderRepository
from app.services.order_service import UNFINISHED_STATUSES, OrderService
from app.utils.logging import setup_logger

logger = setup_logger(__name__)

RECOVERY_INTERVAL_SECONDS = 5
RECOVERY_GRACE = timedelta(seconds=30)
RECOVERY_BATCH_SIZE = 25


async def recover_batch(after_id: str) -> str:
    async with db.session() as session:
        order_ids = await OrderRepository(session).get_unfinished_order_ids(
            UNFINISHED_STATUSES, datetime.now(UTC) - RECOVERY_GRACE, after_id, RECOVERY_BATCH_SIZE
        )
    for order_id in order_ids:
        try:
            async with db.session() as session:
                repository = OrderRepository(session)
                order = await repository.get_by_id(order_id)
                if order is not None:
                    await OrderService(
                        repository, get_product_client(), get_payment_client()
                    ).resume_order(order)
        except Exception:
            logger.exception("Checkout recovery attempt failed", extra={"order_id": order_id})
    return order_ids[-1] if len(order_ids) == RECOVERY_BATCH_SIZE else ""


async def recover_orders() -> None:
    after_id = ""
    while True:
        try:
            after_id = await recover_batch(after_id)
        except Exception:
            logger.exception("Checkout recovery batch failed")
        await asyncio.sleep(RECOVERY_INTERVAL_SECONDS)
