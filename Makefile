RUFF ?= ruff
MYPY ?= mypy
BASEDPYRIGHT ?= basedpyright
PYTEST ?= pytest
PYTHON39 ?= /usr/bin/python3
PYTHON ?= python3
SHELLCHECK ?= shellcheck
AGY ?= agy

.PHONY: check test-e2e clean

check:
	$(RUFF) check .
	$(RUFF) format --check .
	$(MYPY)
	$(BASEDPYRIGHT)
	$(PYTEST) -m "not e2e" -v
	@if [ -x "$(PYTHON39)" ]; then \
		echo "Verifying guard under $(PYTHON39) -I"; \
		tmpdir=$$(mktemp -d); \
		trap 'rm -rf "$$tmpdir"' EXIT; \
		printf '{"modelName":"gemini-4-neon-xhigh"}' | XDG_CONFIG_HOME="$$tmpdir" "$(PYTHON39)" -I ./scripts/model_guard.py pre-invocation | grep -q '"terminationBehavior":"terminate"'; \
		mkdir -p "$$tmpdir/single-agy-model"; \
		printf '{"model":"gemini-4-neon","effort":"xhigh"}\n' > "$$tmpdir/single-agy-model/config.json"; \
		printf '{"modelName":"gemini-4-neon-xhigh"}' | XDG_CONFIG_HOME="$$tmpdir" "$(PYTHON39)" -I ./scripts/model_guard.py pre-invocation | grep -qx '{}'; \
		printf '{"modelName":"gemini-4-neon-high"}' | XDG_CONFIG_HOME="$$tmpdir" "$(PYTHON39)" -I ./scripts/model_guard.py pre-invocation | grep -q '"terminationBehavior":"terminate"'; \
	fi
	@if command -v $(SHELLCHECK) >/dev/null 2>&1; then \
		echo "Running shellcheck on hooks.json commands"; \
		$(PYTHON) -c 'import json, sys; h = json.load(open("hooks.json", encoding="utf-8"))["single-agy-model-guard"]; cmds = [x["command"] for x in h["PreInvocation"]] + [x["command"] for g in h["PreToolUse"] for x in g["hooks"]]; sys.stdout.write("\n".join(cmds) + "\n")' | while IFS= read -r cmd; do \
			printf '%s\n' "$$cmd" | $(SHELLCHECK) -s sh -; \
		done; \
	else \
		echo "shellcheck not found; skipping shellcheck"; \
	fi
	@if command -v $(AGY) >/dev/null 2>&1; then \
		$(AGY) plugin validate --strict .; \
	else \
		echo "agy not found; skipping agy plugin validate"; \
	fi

test-e2e:
	AGY_E2E=1 $(PYTEST) -m e2e -v

clean:
	rm -rf .mypy_cache .pytest_cache .ruff_cache __pycache__ scripts/__pycache__ tests/__pycache__
