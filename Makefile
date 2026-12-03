.PHONY: install run seed test lint format check audit eval-noise eval-text eval-audio samples partner-demo docker

install:
	pip install -r requirements-dev.txt

run:
	uvicorn app.web:create_app --factory --reload --port 8000

seed:
	python -m app.seed

test:
	pytest --cov --cov-report=term-missing

lint:
	ruff check .
	ruff format --check .

format:
	ruff format .
	ruff check --fix .

check: lint test

audit:
	pip-audit -r requirements.txt

samples:
	python -m eval.make_samples

eval-noise:
	python -m eval.noise_eval --speech eval/samples/*.wav --references eval/samples/references.json --snr 20 10 5 0

eval-text:
	python -m eval.corrections_eval --mode text

eval-audio:
	python -m eval.corrections_eval --mode audio
	python -m eval.corrections_eval --mode audio --snr 5

partner-demo:
	python -m partner.synthetic
	python -m partner.golden partner/out/synthetic.ndjson

docker:
	docker build -t bill-buddy-voice .
	docker run --rm -p 8080:8080 --env-file .env bill-buddy-voice
