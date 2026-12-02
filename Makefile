# alfred2mqtt — local CI / release. Works with podman (preferred) or docker;
# override with ENGINE=docker. OWNER defaults to the git remote owner.

REGISTRY   ?= ghcr.io
OWNER      ?= $(shell git config --get remote.origin.url 2>/dev/null | sed -E 's|.*[:/]([^/]+)/[^/]+(\.git)?$$|\1|')
NAME       ?= alfred2mqtt
IMAGE      ?= $(REGISTRY)/$(OWNER)/$(NAME)

ENGINE     ?= $(shell command -v podman 2>/dev/null || command -v docker 2>/dev/null)
ENGINE_NAME := $(notdir $(ENGINE))

PKG_VERSION := $(shell sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
VERSION    ?= $(shell git describe --tags --exact-match 2>/dev/null || echo v$(PKG_VERSION))
IMG_TAG    := $(patsubst v%,%,$(VERSION))
PLATFORMS  ?= linux/amd64,linux/arm64
PYTHON     ?= python3
VENV       := .venv

.DEFAULT_GOAL := help

.PHONY: help
help: ## List targets
	@grep -hE '^[a-zA-Z0-9_-]+:.*## ' $(MAKEFILE_LIST) \
	  | awk 'BEGIN{FS=":.*## "}{printf "  \033[36m%-14s\033[0m %s\n",$$1,$$2}'
	@echo "\n  ENGINE=$(ENGINE_NAME)  IMAGE=$(IMAGE)  VERSION=$(VERSION)"

.PHONY: engine
engine:
	@test -n "$(ENGINE)" || { echo "No container engine (install podman/docker or set ENGINE=...)"; exit 1; }

$(VENV): ## Create the dev virtualenv
	$(PYTHON) -m venv $(VENV)
	$(VENV)/bin/pip install -q -e . pytest

.PHONY: test
test: $(VENV) ## Run the unit tests
	$(VENV)/bin/python -m pytest -q

.PHONY: lint
lint: $(VENV) ## Byte-compile the package (quick sanity check)
	$(VENV)/bin/python -m compileall -q alfred2mqtt

.PHONY: build
build: engine ## Build the image for the local arch
	@test -f secrets/alfred_app.json || echo "WARNING: secrets/alfred_app.json missing; image will not fetch keys from the cloud (run tools/extract_app_constants.py)"
	$(ENGINE) build -t $(IMAGE):$(IMG_TAG) -t $(IMAGE):latest .

.PHONY: ci
ci: test lint build ## Local CI: test + lint + build

.PHONY: login
login: engine ## Registry login (uses $$GHCR_TOKEN, else `gh auth token`)
	@test -n "$(OWNER)" || { echo "OWNER is empty (set OWNER=... or a git remote)"; exit 1; }
	@printf '%s' "$${GHCR_TOKEN:-$$(gh auth token 2>/dev/null)}" \
	  | $(ENGINE) login $(REGISTRY) -u "$(OWNER)" --password-stdin

.PHONY: push
push: engine ## Build + push the multi-arch image
	@test -f secrets/alfred_app.json || echo "WARNING: secrets/alfred_app.json missing; image will not fetch keys from the cloud (run tools/extract_app_constants.py)"
ifeq ($(ENGINE_NAME),podman)
	-@$(ENGINE) manifest rm $(IMAGE):$(IMG_TAG) >/dev/null 2>&1
	-@$(ENGINE) rmi -f $(IMAGE):$(IMG_TAG) >/dev/null 2>&1
	$(ENGINE) build --platform $(PLATFORMS) --manifest $(IMAGE):$(IMG_TAG) .
	$(ENGINE) manifest push --all $(IMAGE):$(IMG_TAG) docker://$(IMAGE):$(IMG_TAG)
	$(ENGINE) manifest push --all $(IMAGE):$(IMG_TAG) docker://$(IMAGE):latest
else
	@$(ENGINE) buildx inspect a2m >/dev/null 2>&1 || $(ENGINE) buildx create --name a2m >/dev/null
	$(ENGINE) buildx build --builder a2m --platform $(PLATFORMS) \
	  -t $(IMAGE):$(IMG_TAG) -t $(IMAGE):latest --push .
endif

.PHONY: tag
tag: ## Create the git tag $(VERSION)
	git tag -a $(VERSION) -m "$(VERSION)"

.PHONY: release
release: test lint push ## Full local release
	@echo "Released $(IMAGE):$(IMG_TAG). Next: 'make tag' then 'git push origin $(VERSION)'."

.PHONY: clean
clean: ## Remove build artifacts
	rm -rf build dist *.egg-info
