# Pinned by digest; the image bundles shellcheck, which actionlint runs on every run: block.
ACTIONLINT_IMAGE := rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667

.PHONY: lint test

# Lint the workflow files (and the shell inside them) with actionlint, then the consumer starter
# workflow, which lives outside .github/workflows so it does not run in this repo.
lint:
	docker run --rm -v "$(CURDIR):/repo:ro" -w /repo $(ACTIONLINT_IMAGE) -color
	docker run --rm -v "$(CURDIR):/repo:ro" -w /repo $(ACTIONLINT_IMAGE) -color templates/pipeline.yml

# Unit tests for the plan and deploy-gitops actions; standard library only.
test:
	python3 -m unittest discover -s actions/plan/tests -v
	python3 -m unittest discover -s actions/deploy-gitops/tests -v
