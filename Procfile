web: gunicorn --chdir web app:app --bind 0.0.0.0:${PORT:-8010} --workers 2 --threads 4 --timeout 600 --graceful-timeout 30 --access-logfile - --error-logfile -
