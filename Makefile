.PHONY: all sdk skeleton check test verify clean

all: check

sdk:
	$(MAKE) -C bench/sdk

skeleton:
	$(MAKE) -C bench/sdk skeleton

check:
	./scripts/check.sh

test:
	python3 -m unittest discover -s tests -v

verify:
	./scripts/verify.sh

clean:
	$(MAKE) -C bench/sdk clean
