"""Run the Dibs API:  python -m dibs

Configuration comes from the environment. Debug mode is
never enabled here: a caller must never see a stack trace.
"""

import logging

from . import logs
from .config import Settings
from .interface.app import create_app
from .wiring import build_api

log = logging.getLogger("dibs")


def main():
    settings = Settings.from_env()
    logs.configure("api", settings.log_level)
    app = create_app(build_api(settings))
    log.info("Dibs API listening", extra={"host": settings.host, "port": settings.port,
                                          "spot_locking": settings.spot_locking})
    app.run(host=settings.host, port=settings.port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
