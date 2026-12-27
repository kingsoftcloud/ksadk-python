"""Validate signed program connection responses before opening a transport."""

from urllib.parse import urlsplit


def program_ticket(issued: dict, agent_id: str, *, websocket: bool) -> tuple[str, str, str]:
    """Return the endpoint, its HTTPS origin and the one-use ticket."""
    endpoint = issued.get("ws_url" if websocket else "origin")
    ticket = issued.get("ticket")
    if issued.get("agent_id") != agent_id or not isinstance(ticket, str) or not ticket:
        raise ValueError("Invalid program connection ticket")
    if not isinstance(endpoint, str):
        raise ValueError("Missing program connection endpoint")
    parsed = urlsplit(endpoint)
    origin = f"https://{parsed.netloc}"
    expected = f"wss://{parsed.netloc}/s/program/openclaw" if websocket else origin
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.port == 0
        or endpoint != expected
    ):
        raise ValueError("Invalid program connection endpoint")
    return endpoint, origin, ticket
