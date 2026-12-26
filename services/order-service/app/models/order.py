"""Order SQLAlchemy model."""

from decimal import Decimal
import uuid

from sqlalchemy import ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

STATUS_RESERVING = "reserving"


class Order(Base, TimestampMixin):
    __tablename__ = "orders"
    # Keys are unique per user so one user can never claim or probe another's.
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_orders_user_idempotency_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    product_id: Mapped[str] = mapped_column(String(36), nullable=False)
    quantity: Mapped[int] = mapped_column(nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending"
    )  # reserving, payment_unknown, confirmed, failed, or legacy pending
    payment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False, index=True)


class OrderPaymentInput(Base):
    __tablename__ = "order_payment_inputs"

    order_id: Mapped[str] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True
    )
    card_last_four: Mapped[str | None] = mapped_column(String(4), nullable=True)


class OrderStockReservation(Base):
    """Marks orders that use order-keyed reservations in the product service."""

    __tablename__ = "order_stock_reservations"

    order_id: Mapped[str] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True
    )
