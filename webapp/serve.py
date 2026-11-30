"""Run Momentwave with waitress, a production WSGI server (pip install waitress).

    python3 -m webapp.serve

Same settings as `python3 -m webapp.app` (MOMENTWAVE_BIND, MOMENTWAVE_PORT...).
For access from outside your home network, put an HTTPS reverse proxy in
front (see README) and set MOMENTWAVE_BEHIND_PROXY=1.
"""
import config
from pipeline.common import db
from webapp.app import app, setup_logging


def main():
    from waitress import serve

    setup_logging()
    db.init_db()
    print(f"Momentwave (waitress) on http://{config.WEBAPP_HOST}:{config.WEBAPP_PORT}")
    # Naming a big face cluster runs exiftool per photo inside the request;
    # enough threads keep the rest of the app responsive meanwhile.
    serve(app, host=config.WEBAPP_HOST, port=config.WEBAPP_PORT, threads=8)


if __name__ == "__main__":
    main()
