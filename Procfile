web: gunicorn --chdir web app:app --bind 0.0.0.0:${PORT:-8010} --workers 1 --threads 8 --timeout 1500 --graceful-timeout 30 --access-logfile - --error-logfile -
