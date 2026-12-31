class Unavailable(Exception):
    """Network error or 5xx from a peer; the outcome is unknown and the call may be retried."""

    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message or f"unavailable ({status})")
        self.status = status