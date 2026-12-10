PYTHON ?= python3

.PHONY: check
check:
	$(PYTHON) -m unittest discover -s tests -v
	@for package in packages/*/PKGBUILD; do bash -n "$$package" || exit; done
	actionlint
