import json
from pathlib import Path

_config = None

def load_config():
    """Load configuration from config.json. Cached after first load."""
    global _config
    if _config is None:
        config_path = Path(__file__).parent.parent.parent / "config.json"
        with open(config_path) as f:
            _config = json.load(f)
    return _config

def get_quick_order_amount():
    """Get the quick order amount from config."""
    return load_config().get('quick_order_amount', 500)
