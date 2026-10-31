def ok(data) -> dict:
    """Standard success envelope. Errors are rendered by the AppError handler
    in main.py as ``{"success": false, "detail": ...}``."""
    return {"success": True, "data": data}
