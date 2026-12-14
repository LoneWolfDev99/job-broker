.DEFAULT_GOAL := help
.PHONY: help install test lint fmt run replay backup

help:  ## show this help
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-10s %s\n", $$1, $$2}'

install:  ## create .venv and install locked dependencies (uv)
	uv sync

test:  ## run the tests
	uv run pytest -q

lint:  ## check code style
	uv run ruff check .

fmt:  ## fix lint issues automatically
	uv run ruff check . --fix

run:  ## start the API on http://localhost:8000 (docs at /docs)
	uv run uvicorn broker.main:app --port 8000 --reload

replay:  ## replay the week trace, comparing fair vs fifo
	uv run python -m broker.replay data/01a_trace.csv --compare fair,fifo

backup:  ## online copy of the SQLite database
	sqlite3 data/broker.db ".backup 'data/backup-$$(date +%Y%m%d-%H%M%S).db'"
