"""Domain/API errors mapped to a consistent JSON envelope by app.main."""


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def not_found(what: str = "Resource") -> ApiError:
    return ApiError(404, "NOT_FOUND", f"{what} not found.")


def conflict(code: str, message: str) -> ApiError:
    return ApiError(409, code, message)


def validation_error(code: str, message: str) -> ApiError:
    return ApiError(422, code, message)


def forbidden(message: str = "You do not own this resource.") -> ApiError:
    return ApiError(403, "FORBIDDEN", message)
