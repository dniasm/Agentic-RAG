"""Helpers for protobuf messages shared by the services and the orchestrator."""


def optional(message, field: str):
    """The value of an `optional` field, or None when it was not set."""
    return getattr(message, field) if message.HasField(field) else None
