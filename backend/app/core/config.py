import json
from pathlib import Path

_config = None

CONFIG_PATH = Path(__file__).parent.parent.parent / "config.json"


def load_config(force_reload: bool = False):
    """Load configuration from config.json. Cached after first load."""
    global _config
    if _config is None or force_reload:
        with open(CONFIG_PATH) as f:
            _config = json.load(f)
    return _config


def get_quick_order_amount():
    """Get the quick order amount from config."""
    return load_config().get('quick_order_amount', 500)
