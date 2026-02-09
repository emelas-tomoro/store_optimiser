UV ?= uv
DOCKER_IMAGE ?= store-optimiser:latest
INPUT ?= docs/7969_Apeldoorn_Plattegrond_Warenindeling DEF.pdf
OUTPUT ?= output/7969_apeldoorn_layout.json
STORE_ID ?= 7969_apeldoorn
PAGE ?= 1
EXTRA_ARGS ?=

.PHONY: sync lock extract docker-build docker-extract clean

sync:
	$(UV) sync

lock:
	$(UV) lock

extract:
	$(UV) run store-plan-extractor \
		--input "$(INPUT)" \
		--output "$(OUTPUT)" \
		--store-id "$(STORE_ID)" \
		--page "$(PAGE)" \
		$(EXTRA_ARGS)

docker-build:
	docker build -t $(DOCKER_IMAGE) .

docker-extract:
	mkdir -p output
	docker run --rm \
		-v "$(CURDIR)/docs:/app/docs:ro" \
		-v "$(CURDIR)/output:/app/output" \
		$(DOCKER_IMAGE) \
		--input "/app/$(INPUT)" \
		--output "/app/$(OUTPUT)" \
		--store-id "$(STORE_ID)" \
		--page "$(PAGE)" \
		$(EXTRA_ARGS)

clean:
	rm -rf __pycache__ src/__pycache__ src/store_optimiser/__pycache__
