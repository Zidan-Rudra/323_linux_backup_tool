PYTHON ?= python3
PREFIX ?= /usr/local

.PHONY: all test test-root lint build install uninstall clean

all: test build

test:
	$(PYTHON) -m pytest -q tests

# Ownership, device nodes and setuid restore are only exercised as root.
test-root:
	sudo $(PYTHON) -m pytest -q tests

lint:
	$(PYTHON) -m pyflakes bksys tests

build: dist/bksys

dist/bksys: $(wildcard bksys/*.py)
	mkdir -p dist
	$(PYTHON) -c 'from bksys.repository import build_zipapp; build_zipapp("dist/bksys")'
	@echo "built $@ -- a single executable file; copy it anywhere and run it"

install: build
	./install.sh --prefix $(PREFIX)

uninstall:
	./uninstall.sh --prefix $(PREFIX)

clean:
	rm -rf dist build *.egg-info .pytest_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
