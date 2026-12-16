"""Production WSGI entrypoint for Waitress (Windows) or Gunicorn (Linux)."""
import os
from app import PORT, app

if __name__ == "__main__":
    from waitress import serve

    serve(app, host="0.0.0.0", port=int(os.environ.get("PORT", PORT)), threads=8)
