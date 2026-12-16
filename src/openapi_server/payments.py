"""A mock payment gateway that runs in-process (no network, works offline).

It behaves like Stripe's test mode:

    Card number            Result
    4242 4242 4242 4242    approved (visa)
    5555 5555 5555 4444    approved (mastercard)
    4000 0000 0000 0002    declined: card_declined
    4000 0000 0000 9995    declined: insufficient_funds
    any other valid number approved
    expiry in the past     declined: expired_card

    Token (via PATCH paymentToken)          Result
    tok_visa / tok_mastercard / tok_amex    approved
    tok_chargeDeclined                      declined: card_declined
    tok_chargeDeclinedInsufficientFunds     declined: insufficient_funds
    tok_chargeDeclinedExpiredCard           declined: expired_card
    any other tok_...                       approved

Card handling rules
-------------------
* The number and CVC arrive as SecretStr, so they never show up in a repr,
  a log line or model_dump(). They are read once, here, and then dropped.
* What leaves this module is a fake token, the brand and the last 4 digits.
* Malformed input (bad checksum, wrong length, bad CVC) is a 400 the user can
  fix - not a decline. A decline is a 402 and cancels the order.
"""

import secrets
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field, SecretStr

from openapi_server.errors import ApiError

TOKEN_PATTERN = r"^tok_[A-Za-z0-9_]{1,100}$"

DECLINED_CARDS = {
    "4000000000000002": "card_declined",
    "4000000000009995": "insufficient_funds",
}
DECLINED_TOKENS = {
    "tok_chargeDeclined": "card_declined",
    "tok_chargeDeclinedInsufficientFunds": "insufficient_funds",
    "tok_chargeDeclinedExpiredCard": "expired_card",
}
TEST_TOKENS = {  # token -> (brand, last4), as Stripe's test tokens
    "tok_visa": ("visa", "4242"),
    "tok_mastercard": ("mastercard", "4444"),
    "tok_amex": ("amex", "8431"),
}


class CardDetails(BaseModel):
    number: SecretStr = Field(..., description="Card number; spaces and dashes are ignored.")
    exp_month: int = Field(..., alias="expMonth", ge=1, le=12)
    exp_year: int = Field(..., alias="expYear", ge=2000, le=2100)
    cvc: SecretStr
    holder_name: Optional[str] = Field(None, alias="holderName", max_length=100)

    model_config = {"populate_by_name": True}


class ConfirmRequest(BaseModel):
    """Optional body of POST /orders/{id}/confirm. Without it, the paymentToken
    set earlier with PATCH is charged."""

    card: Optional[CardDetails] = None


@dataclass(frozen=True)
class ChargeResult:
    approved: bool
    token: str
    charge_id: Optional[str] = None
    decline_code: Optional[str] = None
    brand: Optional[str] = None
    last4: Optional[str] = None


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def _brand(digits: str) -> str:
    if digits[0] == "4":
        return "visa"
    if digits[:2] in ("34", "37"):
        return "amex"
    if 51 <= int(digits[:2]) <= 55 or 2221 <= int(digits[:4]) <= 2720:
        return "mastercard"
    return "unknown"


def _invalid(message: str) -> ApiError:
    return ApiError(400, "INVALID_CARD", message)


class MockGateway:
    def charge_card(self, card: CardDetails, amount: Decimal, currency: str, now: datetime) -> ChargeResult:
        digits = card.number.get_secret_value().replace(" ", "").replace("-", "")
        cvc = card.cvc.get_secret_value()
        if not digits.isdigit() or not 12 <= len(digits) <= 19 or not _luhn_ok(digits):
            raise _invalid("The card number is not valid.")
        brand = _brand(digits)
        if not cvc.isdigit() or len(cvc) != (4 if brand == "amex" else 3):
            raise _invalid("The card security code is not valid.")

        token = f"tok_{secrets.token_hex(12)}"  # what we keep instead of the number
        last4 = digits[-4:]
        decline = DECLINED_CARDS.get(digits)
        if decline is None and (card.exp_year, card.exp_month) < (now.year, now.month):
            decline = "expired_card"
        del digits, cvc
        return self._result(token, decline, brand, last4)

    def charge_token(self, token: str, amount: Decimal, currency: str) -> ChargeResult:
        brand, last4 = TEST_TOKENS.get(token, (None, None))
        return self._result(token, DECLINED_TOKENS.get(token), brand, last4)

    @staticmethod
    def _result(token, decline, brand, last4) -> ChargeResult:
        if decline:
            return ChargeResult(False, token, decline_code=decline, brand=brand, last4=last4)
        return ChargeResult(True, token, charge_id=f"ch_{secrets.token_hex(12)}", brand=brand, last4=last4)


GATEWAY = MockGateway()
