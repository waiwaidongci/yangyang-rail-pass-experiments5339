.PHONY: test demo run
test:
	python3 -m unittest
demo:
	python3 -m service demo
run:
	python3 -m service serve
