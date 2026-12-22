SHELL = /bin/sh

.PHONY: all test verify

all: .build/recent

.build/Generation.o: Sources/Generation.c Sources/Generation.h
	@mkdir -p .build
	xcrun --sdk macosx clang -std=c17 -O2 -Wall -Wextra -Werror -c $< -o $@

.build/recent: Sources/Recent.swift Sources/Inventory.swift .build/Generation.o
	xcrun --sdk macosx swiftc -O -parse-as-library -module-cache-path .build/modules -whole-module-optimization \
		-import-objc-header Sources/Generation.h $^ -o $@

test: all
	/usr/bin/python3 -IsB -m unittest discover -s tests

verify: test
	/usr/bin/python3 -IsB tests/integration.py
