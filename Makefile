.PHONY: install dev test run docker-build docker-up docker-down clean

PY ?= python3

install:
	$(PY) -m pip install -r requirements-dev.txt

test:
	$(PY) -m pytest

run:
	AD_DB_PATH=$${AD_DB_PATH:-data/ad_scheduler.db} uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

docker-build:
	docker compose build

docker-up:
	docker compose up --build

docker-down:
	docker compose down

clean:
	rm -rf .pytest_cache app/__pycache__ tests/__pycache__ data *.db *.db-wal *.db-shm
