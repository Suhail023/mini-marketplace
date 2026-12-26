"""Service-to-service endpoints. Not routed by the gateway; require the internal token."""

from fastapi import APIRouter, Depends, Response

from app.contracts.product import (
    StockDecrementRequest,
    StockIncrementRequest,
    StockReservationRequest,
    StockResponse,
)
from app.dependencies import get_product_service
from app.services.product_service import ProductService
from common.auth import require_internal_service

router = APIRouter(
    prefix="/internal/products",
    tags=["Internal"],
    dependencies=[Depends(require_internal_service)],
)


@router.post("/{product_id}/stock/decrement", response_model=StockResponse)
async def decrement_stock(
    product_id: str,
    request: StockDecrementRequest,
    service: ProductService = Depends(get_product_service),
) -> StockResponse:
    return await service.decrement_stock(product_id, request.quantity)


@router.post("/{product_id}/stock/increment", response_model=StockResponse)
async def increment_stock(
    product_id: str,
    request: StockIncrementRequest,
    service: ProductService = Depends(get_product_service),
) -> StockResponse:
    return await service.increment_stock(product_id, request.quantity)


@router.post("/{product_id}/stock/release", response_model=StockResponse)
async def release_stock(
    product_id: str,
    request: StockReservationRequest,
    service: ProductService = Depends(get_product_service),
) -> StockResponse:
    return await service.increment_stock(product_id, request.quantity, request.order_id)


@router.post("/{product_id}/stock/reservations", response_model=StockResponse)
async def reserve_stock(
    product_id: str,
    request: StockReservationRequest,
    service: ProductService = Depends(get_product_service),
) -> StockResponse:
    return await service.reserve_stock(product_id, request.quantity, request.order_id)


@router.post("/{product_id}/stock/reservations/release", status_code=204)
async def release_reservation(
    product_id: str,
    request: StockReservationRequest,
    service: ProductService = Depends(get_product_service),
) -> Response:
    await service.release_reservation(product_id, request.quantity, request.order_id)
    return Response(status_code=204)
