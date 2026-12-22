class AuthorizationLost(Exception):
    """The user's internal-system token can no longer be used; re-authorization is required."""

    def __init__(self, agent_user_id: str, system: str | None = None):
        super().__init__("authorization lost")
        self.agent_user_id = agent_user_id
        self.system = system


class InternalError(Exception):
    """4xx answer from the internal system (e.g. 403/404/409)."""

    def __init__(self, status: int, code: str, message: str = "", details: dict | None = None):
        super().__init__(f"{status} {code}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class Unavailable(Exception):
    """Network error or 5xx from a peer; the outcome is unknown and the call may be retried."""

    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message or f"unavailable ({status})")
        self.status = status


class OAuthRejected(Exception):
    """The internal system refused a code / refresh token (invalid_grant etc.)."""
