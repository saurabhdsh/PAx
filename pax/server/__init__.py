"""PAx HTTP service. Install with `pip install "pax[server]"` and run `pax serve`."""
from .app import create_app

__all__ = ["create_app"]
