"""
DevSync Server Launcher (Backward-Compatible Entrypoint)
Delegates to the reorganized server module at backend/server.py so both
`python server.py` and `python -m backend.server` work identically.
"""

from backend.server import *  # noqa: F401,F403
from backend.server import run

if __name__ == "__main__":
    run()
