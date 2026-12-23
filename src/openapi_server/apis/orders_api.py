# coding: utf-8

from typing import Dict, List  # noqa: F401
import importlib
import pkgutil

from openapi_server.apis.orders_api_base import BaseOrdersApi
import openapi_server.impl

from fastapi import (  # noqa: F401
    APIRouter,
    Body,
    Cookie,
    Depends,
    Form,
    Header,
    HTTPException,
    Path,
    Query,
    Response,
    Security,
    status,
)

from typing import Any, Optional
from openapi_server.models.error import Error
from openapi_server.models.order import Order
from openapi_server.models.order_create_request import OrderCreateRequest
from openapi_server.models.order_patch_request import OrderPatchRequest
from openapi_server.models.extra_models import TokenModel  # noqa: F401
from openapi_server.payments import ConfirmRequest
from openapi_server.security_api import get_token_bearerAuth

router = APIRouter()

IDEMPOTENCY_KEY = Header(
    None,
    alias="Idempotency-Key",
    max_length=255,
    description="Optional. Repeating a request with the same key (and the same body) "
    "returns the original response instead of doing the work twice.",
)

ns_pkg = openapi_server.impl
for _, name, _ in pkgutil.iter_modules(ns_pkg.__path__, ns_pkg.__name__ + "."):
    importlib.import_module(name)


@router.post(
    "/orders",
    status_code=201,
    responses={
        201: {"model": Order, "description": "Order created in PENDING state"},
        400: {"model": Error, "description": "Invalid request"},
        409: {"description": "One or more of the requested seats are no longer available"},
    },
    tags=["Orders"],
    summary="Create an order (status PENDING, seats put on hold)",
    response_model_by_alias=True,
)
async def orders_post(
    response: Response,
    order_create_request: OrderCreateRequest = Body(..., description=""),
    idempotency_key: Optional[str] = IDEMPOTENCY_KEY,
    token_bearerAuth: TokenModel = Security(
        get_token_bearerAuth
    ),
) -> Order:
    """Creates the order and references the showing by id. Theater name, location, date and time are NOT sent here - they are read from the showing on the server. The response includes holdExpiresAt. """
    if not BaseOrdersApi.subclasses:
        raise HTTPException(status_code=500, detail="Not implemented")
    return await BaseOrdersApi.subclasses[0]().orders_post(
        order_create_request, token_bearerAuth.sub, idempotency_key, response
    )


@router.get(
    "/orders/{orderId}",
    responses={
        200: {"model": Order, "description": "Order details"},
        404: {"model": Error, "description": "Resource not found"},
    },
    tags=["Orders"],
    summary="Get an order and its details",
    response_model_by_alias=True,
)
async def orders_order_id_get(
    orderId: str = Path(..., description=""),
    token_bearerAuth: TokenModel = Security(
        get_token_bearerAuth
    ),
) -> Order:
    if not BaseOrdersApi.subclasses:
        raise HTTPException(status_code=500, detail="Not implemented")
    return await BaseOrdersApi.subclasses[0]().orders_order_id_get(orderId, token_bearerAuth.sub)


@router.delete(
    "/orders/{orderId}",
    status_code=204,
    response_class=Response,
    responses={
        204: {"description": "Order cancelled"},
        404: {"model": Error, "description": "Resource not found"},
        409: {"model": Error, "description": "Already cancelled or expired, a ticket was scanned, or the showing has ended"},
        423: {"model": Error, "description": "Locked: from 3 hours before the showing starts until it ends"},
    },
    tags=["Orders"],
    summary="Cancel an order",
    response_model_by_alias=True,
)
async def orders_order_id_delete(
    orderId: str = Path(..., description=""),
    token_bearerAuth: TokenModel = Security(
        get_token_bearerAuth
    ),
) -> None:
    """A deliberate cancellation by the user. Releases the seats and triggers a refund if the order was already paid. This is NOT the same as a hold that simply expired. """
    if not BaseOrdersApi.subclasses:
        raise HTTPException(status_code=500, detail="Not implemented")
    return await BaseOrdersApi.subclasses[0]().orders_order_id_delete(orderId, token_bearerAuth.sub)


@router.patch(
    "/orders/{orderId}",
    responses={
        200: {"model": Order, "description": "Updated order"},
        404: {"model": Error, "description": "Resource not found"},
        409: {"description": "Order is not PENDING (already confirmed, cancelled or expired)"},
    },
    tags=["Orders"],
    summary="Update a PENDING order (partial update)",
    response_model_by_alias=True,
)
async def orders_order_id_patch(
    orderId: str = Path(..., description=""),
    order_patch_request: OrderPatchRequest = Body(..., description=""),
    token_bearerAuth: TokenModel = Security(
        get_token_bearerAuth
    ),
) -> Order:
    """Fills in the order piece by piece while it is still on hold - seats, payment, passenger name. Only the fields you send are changed; everything else stays as it was. Allowed only while status is PENDING. """
    if not BaseOrdersApi.subclasses:
        raise HTTPException(status_code=500, detail="Not implemented")
    return await BaseOrdersApi.subclasses[0]().orders_order_id_patch(orderId, order_patch_request, token_bearerAuth.sub)


@router.post(
    "/orders/{orderId}/confirm",
    responses={
        200: {"model": Order, "description": "Order confirmed"},
        400: {"model": Error, "description": "Malformed card details (order stays PENDING)"},
        402: {"model": Error, "description": "Payment declined: the order is CANCELLED and its seats released"},
        409: {"description": "Order is not PENDING, details are missing, or the Idempotency-Key was used for another request"},
    },
    tags=["Orders"],
    summary="Confirm the order",
    response_model_by_alias=True,
)
async def orders_order_id_confirm_post(
    response: Response,
    orderId: str = Path(..., description=""),
    confirm_request: Optional[ConfirmRequest] = Body(None),
    idempotency_key: Optional[str] = IDEMPOTENCY_KEY,
    token_bearerAuth: TokenModel = Security(
        get_token_bearerAuth
    ),
) -> Order:
    """Checkout. Charges the card sent in the body, or else the paymentToken saved with PATCH, through the (mock) payment gateway. On success the status becomes CONFIRMED and one ticket per seat is issued (GET /orders/{orderId}/tickets). On a decline the order is CANCELLED and its seats are released at once. The card number and CVC are never stored: only the brand and the last 4 digits. """
    if not BaseOrdersApi.subclasses:
        raise HTTPException(status_code=500, detail="Not implemented")
    return await BaseOrdersApi.subclasses[0]().orders_order_id_confirm_post(
        orderId, token_bearerAuth.sub, confirm_request, idempotency_key, response
    )
