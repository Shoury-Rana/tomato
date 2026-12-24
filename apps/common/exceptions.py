"""Consistent error format and API exception helpers."""

from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.response import Response
from rest_framework.views import exception_handler


class AppAPIError(APIException):
    """Domain error that serializes into the standard error envelope."""

    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "BAD_REQUEST"
    default_detail = "Request could not be processed."

    def __init__(
        self,
        message: str,
        code: str | None = None,
        http_status: int | None = None,
        details: dict | None = None,
    ):
        self.error_code = code or self.default_code
        self.error_message = message
        self.error_details = details or {}
        if http_status is not None:
            self.status_code = http_status
        super().__init__(detail=message, code=self.error_code)


def error_response(
    code: str,
    message: str,
    http_status: int = status.HTTP_400_BAD_REQUEST,
    details: dict | None = None,
) -> Response:
    return Response(
        {
            "error": {
                "code": code,
                "message": message,
                "details": details or {},
            }
        },
        status=http_status,
    )


def _status_to_code(http_status: int) -> str:
    mapping = {
        400: "VALIDATION_ERROR",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        405: "METHOD_NOT_ALLOWED",
        409: "CONFLICT",
        429: "RATE_LIMITED",
    }
    return mapping.get(http_status, "ERROR")


def _extract_message(data) -> str:
    if isinstance(data, dict):
        if "detail" in data:
            return str(data["detail"])
        for key, value in data.items():
            if isinstance(value, list) and value:
                return f"{key}: {value[0]}"
            return f"{key}: {value}"
    if isinstance(data, list) and data:
        return str(data[0])
    return str(data)


def api_exception_handler(exc, context):
    if isinstance(exc, AppAPIError):
        return error_response(
            code=exc.error_code,
            message=exc.error_message,
            http_status=exc.status_code,
            details=exc.error_details,
        )

    response = exception_handler(exc, context)
    if response is None:
        return None

    details = {}
    if isinstance(response.data, dict) and set(response.data.keys()) != {"detail"}:
        details = response.data

    response.data = {
        "error": {
            "code": _status_to_code(response.status_code),
            "message": _extract_message(response.data),
            "details": details,
        }
    }
    return response
