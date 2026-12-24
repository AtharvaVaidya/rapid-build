SHELL = /bin/sh

.PHONY: all test verify constants

all: .build/recent .build/primary

constants: .build/constants

.build/constants: Sources/Constants.swift
	@mkdir -p .build
	host="$$(dirname "$$(xcrun --sdk macosx --find swiftc)")/../lib/swift/host"; \
	xcrun --sdk macosx swiftc -parse-as-library -swift-version 6 -warnings-as-errors \
		-module-cache-path .build/syntax-modules -I "$$host" -L "$$host" \
		-Xlinker -rpath -Xlinker "$$host" $< -o $@

.build/primary: Sources/Primary.c
	@mkdir -p .build
	xcrun --sdk macosx clang -std=c17 -O2 -Wall -Wextra -Werror $< -o $@

.build/Generation.o: Sources/Generation.c Sources/Generation.h
	@mkdir -p .build
	xcrun --sdk macosx clang -std=c17 -O2 -Wall -Wextra -Werror -c $< -o $@

.build/recent: Sources/Recent.swift Sources/Inventory.swift Sources/Restore.swift .build/Generation.o
	xcrun --sdk macosx swiftc -O -parse-as-library -module-cache-path .build/modules -whole-module-optimization \
		-import-objc-header Sources/Generation.h $^ -o $@

test: all constants
	/usr/bin/python3 -IsB -m unittest discover -s tests

verify: test
	/usr/bin/python3 -IsB tests/integration.py
