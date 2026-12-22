import sys
import os
import stat

APP_PATH = '/var/www/webroot/ROOT'

if APP_PATH not in sys.path:
    sys.path.append(APP_PATH)

def set_permissions(path):
    """Make the app readable by the web server; keep .env private to the app's own user."""
    # One chmod per batch of files (`+`), not one process per file, and skip .git: this
    # runs every time a worker process starts.
    os.system(f"find {path} -path {path}/.git -prune -o -type d -exec chmod 755 {{}} +")
    os.system(f"find {path} -path {path}/.git -prune -o -type f -exec chmod 644 {{}} +")
    env_file = os.path.join(path, ".env")
    try:
        # Only tighten .env when this process owns it (and so can still read it at 0600).
        if os.stat(env_file).st_uid == os.getuid():
            os.chmod(env_file, 0o600)
    except OSError:
        pass

set_permissions(APP_PATH)

from dotenv import load_dotenv
load_dotenv('/var/www/webroot/ROOT/.env')

es_user = os.getenv("ES_USER")
es_password = os.getenv("ES_PASSWORD")

if not es_user or not es_password:
    raise RuntimeError("Elasticsearch credentials (ES_USER, ES_PASSWORD) are not set in the environment variables.")

from app import app
application = app
