import os

bind = os.environ.get('GUNICORN_BIND', '0.0.0.0:8080')

# Threaded workers so a slow upstream (LOC image/manifest fetches) can't block
# the whole site. Threads share memory, so this adds concurrency without the
# per-process RAM cost of extra workers. 2 workers x 8 threads = 16 concurrent
# requests, most of them I/O-bound proxy calls that release the GIL on network.
worker_class = 'gthread'
workers = int(os.environ.get('GUNICORN_PROCESSES', '2'))
threads = int(os.environ.get('GUNICORN_THREADS', '8'))
timeout = int(os.environ.get('GUNICORN_TIMEOUT', '120'))

# Recycle each worker after ~500 requests. CPython rarely hands freed memory back to
# the OS, so one large page would otherwise keep a worker's memory high for good.
max_requests = int(os.environ.get('GUNICORN_MAX_REQUESTS', '500'))
max_requests_jitter = 50

# We sit behind nginx on the same host (TLS terminated there); trust only its
# forwarded headers so request.scheme / url_for(_external=True) produce https
# and nobody else can set them.
forwarded_allow_ips = os.environ.get('GUNICORN_FORWARDED_ALLOW_IPS', '127.0.0.1')
secure_scheme_headers = {'X-Forwarded-Proto': 'https'}