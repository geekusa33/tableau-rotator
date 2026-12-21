# Developer tasks. Nothing here touches a real AWS account or Tableau site.
PY ?= python
ARCH ?= $(shell uname -m | sed -e 's/aarch64/arm64/' -e 's/amd64/x86_64/')
TF_DIR := infra/terraform

.PHONY: help install lint test tf-check lambda-package e2e e2e-local e2e-terraform-moto localstack-up localstack-down fake-tableau clean

help:
	@echo "install            pip install -e '.[dev]'"
	@echo "lint               ruff check + ruff format --check"
	@echo "test               unit tests (moto + dummy Tableau, no network)"
	@echo "tf-check           terraform fmt -check and validate"
	@echo "lambda-package     build build/lambda.zip (ARCH=$(ARCH))"
	@echo "e2e                LocalStack (Docker): deploy the Terraform and run the end-to-end scenarios"
	@echo "e2e-local          no Docker: moto server + Step Functions Local (Java) + Lambda shim"
	@echo "e2e-terraform-moto terraform apply/destroy against moto server"
	@echo "fake-tableau       run the dummy Tableau on :8090"

install:
	$(PY) -m pip install -e ".[dev]"

lint:
	ruff check .
	ruff format --check .

test:
	$(PY) -m pytest

tf-check:
	terraform -chdir=$(TF_DIR) fmt -check -recursive
	terraform -chdir=$(TF_DIR) init -backend=false -input=false >/dev/null
	terraform -chdir=$(TF_DIR) validate

lambda-package:
	ARCH=$(ARCH) ./scripts/build_lambda.sh

localstack-up:
	docker compose -f e2e/localstack/docker-compose.yml up -d
	@echo "waiting for LocalStack..."; for i in $$(seq 1 60); do curl -sf http://localhost:4566/_localstack/health >/dev/null && break; sleep 2; done

localstack-down:
	docker compose -f e2e/localstack/docker-compose.yml down

e2e: lambda-package localstack-up
	ARCH=$(ARCH) $(PY) -m e2e.run_localstack

e2e-local:
	$(PY) -m e2e.run_local

e2e-terraform-moto: lambda-package
	$(PY) -m e2e.terraform_moto_check

fake-tableau:
	$(PY) -m tools.fake_tableau --host 0.0.0.0 --port 8090

clean:
	rm -rf build dist .pytest_cache .ruff_cache $(TF_DIR)/.terraform
