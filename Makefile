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
	$(PYTHON) -I ./tools/check_test_assertions.py tests
	$(PYTEST) -m "not e2e" -v
	@if [ -x "$(PYTHON39)" ]; then \
		set -eu; \
		echo "Verifying guard under $(PYTHON39) -I"; \
		tmpdir=$$(mktemp -d); \
		trap 'rm -rf "$$tmpdir"' EXIT; \
		printf '{"hookEventName":"SessionStart"}' | XDG_CONFIG_HOME="$$tmpdir/session" "$(PYTHON39)" -I ./scripts/model_guard.py session-start | grep -qx '{}'; \
		test -f "$$tmpdir/session/single-agy-model/config.json"; \
		printf '{"modelName":"gemini-4-neon-xhigh"}' | XDG_CONFIG_HOME="$$tmpdir/session" "$(PYTHON39)" -I ./scripts/model_guard.py pre-invocation | grep -qx '{}'; \
		printf '{"modelName":"gemini-4-neon-high"}' | XDG_CONFIG_HOME="$$tmpdir/session" "$(PYTHON39)" -I ./scripts/model_guard.py pre-invocation | grep -q '"terminationBehavior":"terminate"'; \
		printf '{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent","args":{"TypeName":"browser","Model":"flash"}}}' | XDG_CONFIG_HOME="$$tmpdir/session" "$(PYTHON39)" -I ./scripts/model_guard.py pre-tool-use-invoke-subagent | grep -qx '{"decision":"allow","overwrite":{"Model":"inherit"}}'; \
		printf '{"hookEventName":"PreToolUse","toolCall":{"name":"invoke_subagent","args":{"TypeName":"browser","Model":"inherit"}}}' | XDG_CONFIG_HOME="$$tmpdir/session" "$(PYTHON39)" -I ./scripts/model_guard.py pre-tool-use-invoke-subagent | grep -qx '{"decision":"allow"}'; \
		printf '{"modelName":"gemini-4-neon-xhigh"}' | XDG_CONFIG_HOME="$$tmpdir/direct" "$(PYTHON39)" -I ./scripts/model_guard.py pre-invocation | grep -qx '{}'; \
		test -f "$$tmpdir/direct/single-agy-model/config.json"; \
		mkdir -p "$$tmpdir/broken/single-agy-model"; \
		ln -s "$$tmpdir/does-not-exist.json" "$$tmpdir/broken/single-agy-model/config.json"; \
		printf '{"modelName":"gemini-4-neon-xhigh"}' | XDG_CONFIG_HOME="$$tmpdir/broken" "$(PYTHON39)" -I ./scripts/model_guard.py pre-invocation | grep -q '"terminationBehavior":"terminate"'; \
		test -L "$$tmpdir/broken/single-agy-model/config.json"; \
		"$(PYTHON39)" -I ./tools/check_test_assertions.py tests; \
	fi
	@if command -v $(SHELLCHECK) >/dev/null 2>&1; then \
		set -eu; \
		echo "Running shellcheck on hooks.json commands"; \
		$(PYTHON) -c 'import json, subprocess, sys; h = json.load(open("hooks.json", encoding="utf-8"))["single-agy-model-guard"]; cmds = [x["command"] for x in h["SessionStart"]] + [x["command"] for x in h["PreInvocation"]] + [x["command"] for g in h["PreToolUse"] for x in g["hooks"]]; [subprocess.run([sys.argv[1], "-s", "sh", "-"], input=c, text=True, check=True) for c in cmds]' "$(SHELLCHECK)"; \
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
	rm -rf .mypy_cache .pytest_cache .ruff_cache __pycache__ scripts/__pycache__ tools/__pycache__ tests/__pycache__
