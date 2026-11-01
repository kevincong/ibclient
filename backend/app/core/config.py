import json
import os
from pathlib import Path

from dotenv import load_dotenv

CONFIG_PATH = Path(__file__).parent.parent.parent / "config.json"
ENV_PATH = Path(__file__).parent.parent.parent.parent / ".env"

# Environment overrides (IB_MODE, IB_HOST, ...) may live in the repo-root .env;
# real environment variables take precedence over it.
load_dotenv(ENV_PATH)

_config = None


def load_config(force_reload: bool = False):
    """Load configuration from config.json. Cached after first load."""
    global _config
    if _config is None or force_reload:
        with open(CONFIG_PATH) as f:
            _config = json.load(f)
    return _config


def get_quick_order_amount():
    """Get the quick order amount from config."""
    return load_config().get("quick_order_amount", 500)


def get_connection_settings() -> dict:
    """TWS/Gateway connection for the active mode.

    ``IB_MODE`` (paper_trading | live_trading) overrides ``default_mode``;
    ``IB_HOST`` / ``IB_PORT`` / ``IB_CLIENT_ID`` override that mode's fields.
    ``IB_CLIENT_ID_OFFSET`` is added to the client id so a second process
    (the MCP server) never collides with the backend's session (TWS error 326).
    """
    config = load_config()
    mode = os.environ.get("IB_MODE") or config.get("default_mode", "paper_trading")
    if mode not in config:
        raise ValueError(f"Unknown IB mode {mode!r}; expected a section of config.json")
    settings = dict(config[mode])
    settings["host"] = os.environ.get("IB_HOST", settings["host"])
    settings["port"] = int(os.environ.get("IB_PORT", settings["port"]))
    settings["client_id"] = int(os.environ.get("IB_CLIENT_ID", settings["client_id"])) + int(
        os.environ.get("IB_CLIENT_ID_OFFSET", 0)
    )
    # Consecutive client ids this process may use: when one is taken (TWS
    # error 326 — e.g. several MCP servers, one per Claude window/session)
    # the next is tried. The backend keeps its single fixed id.
    settings["client_id_pool"] = max(1, int(os.environ.get("IB_CLIENT_ID_POOL", 1)))
    settings["mode"] = mode
    return settings
