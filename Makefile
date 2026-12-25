.PHONY: install test evals seed run staging-check

install:
	pip install -r requirements.txt

test:
	python -m pytest

evals:
	python -m evals.run_evals

seed:
	python -m scripts.seed

run:
	uvicorn --factory app.main:create_app --reload

staging-check:
	bash scripts/staging_check.sh
