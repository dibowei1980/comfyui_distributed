.PHONY: lint typecheck check

lint:
	python -m ruff check master/app/models master/app/schemas master/app/repositories/worker_repo.py master/app/api/v1/scheduler_routes.py worker/app/runtime/startup.py shared master/tests/test_stage_b_api.py

typecheck:
	python -m mypy --follow-imports=skip master/app/models master/app/schemas master/app/repositories/worker_repo.py master/app/api/v1/scheduler_routes.py shared

check: lint typecheck
