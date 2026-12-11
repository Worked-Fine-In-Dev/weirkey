class WeirkeyError(Exception):
    status_code = 400

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class NotFoundError(WeirkeyError):
    status_code = 404


class ForbiddenError(WeirkeyError):
    status_code = 403


class ConflictError(WeirkeyError):
    status_code = 409


class InvalidInputError(WeirkeyError):
    status_code = 422


class PolicyUnavailableError(WeirkeyError):
    status_code = 503


class ExecutorError(WeirkeyError):
    """The target system refused or could not be reached."""

    status_code = 502
