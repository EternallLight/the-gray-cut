.PHONY: run run-release debug build app install test drive audit-key golden benchmark clean

# dev loop: debug build + launch the app
run: debug
	./app/.build/debug/thegraycut

# dogfood loop: optimized build + launch — SwiftUI view updates are several
# times slower at -Onone, so judge editor responsiveness on this target
run-release:
	swift build --package-path app -c release
	./app/.build/release/thegraycut

debug:
	swift build --package-path app

# installer: dist/The Gray Cut.dmg (drag to Applications; drop over an old copy to update)
build: app
	rm -rf dist/dmg && mkdir -p dist/dmg
	ditto "dist/The Gray Cut.app" "dist/dmg/The Gray Cut.app"
	ln -s /Applications dist/dmg/Applications
	hdiutil create -volname "The Gray Cut" -srcfolder dist/dmg -ov -format ULFO "dist/The Gray Cut.dmg"
	rm -rf dist/dmg

# build the installer and copy the app straight into /Applications
install: build
	rm -rf "/Applications/The Gray Cut.app"
	ditto "dist/The Gray Cut.app" "/Applications/The Gray Cut.app"
	open "/Applications/The Gray Cut.app"

# package dist/The Gray Cut.app (release build + bundled Python engine + icon)
app:
	./scripts/make-app.sh

# regression suite for what this branch changed (all of it: ./scripts/regression.sh --all)
test:
	./scripts/regression.sh

# end-to-end smoke test: app drives the real engine headlessly
drive: debug
	./app/.build/debug/thegraycut --drive

audit-key: debug
	uv run python scripts/audit-api-key.py

# regenerate ALL seeded golden fixtures after intentional engine changes
# (single fixture: uv run python tests/test_golden.py generate <name>)
golden:
	uv run python tests/test_golden.py generate

# score the engine cut against the human reference edit (cmux fixture)
benchmark:
	uv run graycut benchmark --reference fixtures/cmux/reference-edit.xml

clean:
	rm -rf app/.build dist
