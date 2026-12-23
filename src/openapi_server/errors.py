"""Application-level errors for the EvenTicket server.

Raise ApiError anywhere in the impl layer, e.g.:
    raise ApiError(404, "SHOWING_NOT_FOUND", f"No showing with id '{showing_id}'.")

The handler turns it into a JSON response that matches the
`Error` model from the OpenAPI spec: {"code": ..., "message": ...}

commit_first=True: db.transaction() commits the work done so far and only then
raises. Use it when the failure itself changes state that must stick, such as
a declined card that cancels the order and releases its seats.
"""

from typing import Dict, Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        commit_first: bool = False,
        headers: Optional[Dict[str, str]] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.commit_first = commit_first
        self.headers = headers

    @property
    def body(self) -> dict:
        return {"code": self.code, "message": self.message}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        request.state.api_error = (exc.code, exc.message)  # read by monitor.py
        return JSONResponse(status_code=exc.status_code, content=exc.body, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        """FastAPI's 422, minus the `input`/`ctx` echo: a rejected request may
        carry card details, and they must not be reflected back or logged."""
        detail = [{k: e[k] for k in ("type", "loc", "msg") if k in e} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": detail})
