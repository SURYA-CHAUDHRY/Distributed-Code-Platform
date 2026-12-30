.PHONY: check up down build-images build test test-unit logs scale-workers

check:
	@./scripts/check-docker.sh

build-images: check
	./scripts/build-images.sh

build: check
	docker compose build

up: build-images
	docker compose up -d --build
	docker compose restart nginx

down:
	docker compose down

logs:
	docker compose logs -f

test: check
	./scripts/integration_test.sh

# Separate invocations: api-service and worker-service both use the `app` package.
test-unit:
	python3 -m pytest api-service/tests -q
	python3 -m pytest worker-service/tests -q

scale-workers: check
	docker compose up -d --scale worker-service=3
