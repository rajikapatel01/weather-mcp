"""Exceptions raised by the services layer.

The tools layer catches these and turns them into MCP error results with text
the model can act on. Services never format messages for the LLM; they just
say precisely what went wrong.
"""


class ServiceError(Exception):
    """Base class so the tools layer can catch everything from services at once."""


class UpstreamUnavailable(ServiceError):
    """Open-Meteo timed out or returned a server error, even after a retry."""


class LocationNotFound(ServiceError):
    """Geocoding returned zero matches for the given name."""


class OutOfForecastRange(ServiceError):
    """Requested time is outside the window Open-Meteo can forecast."""

    def __init__(self, requested: str, earliest: str, latest: str) -> None:
        self.requested = requested
        self.earliest = earliest
        self.latest = latest
        super().__init__(
            f"Requested {requested} is outside the available range {earliest} to {latest}."
        )
