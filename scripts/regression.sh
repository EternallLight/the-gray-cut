#!/usr/bin/env bash
# One-command regression suite (PLAN Phase 7): Python unit tests + goldens +
# xmeml/OTIO structural asserts + engine module self-checks + swift build.
# Golden/subprocess tests SKIP cleanly without the cmux fixture media + warm cache.
#
#     ./scripts/regression.sh [--all]
set -euo pipefail
cd "$(dirname "$0")/.."

ENGINE=1 APP=1
if [ "${1:-}" != --all ] && BASE=$(git merge-base origin/main HEAD 2>/dev/null); then
  CHANGED=$(git diff --name-only --no-renames "$BASE"; git ls-files --others --exclude-standard)
  [ -z "$CHANGED" ] || ENGINE= APP=
  while read -r path; do
    case $path in
      app/Package.*) ENGINE=1 APP=1 ;;
      app/*) APP=1 ;;
      src/*|tests/*|fixtures/*) ENGINE=1 ;;
      ''|docs/*|*.md) ;;
      *) ENGINE=1 APP=1 ;;
    esac
  done <<< "$CHANGED"
fi
[ -n "$ENGINE" ] || echo "SKIPPED Python tests that never use the app: no engine file changed"
[ -n "$APP" ] || echo "SKIPPED native checks that never start the engine: no app file changed"
[ -n "$ENGINE$APP" ] || { echo "PARTIAL RUN: only docs changed, so nothing was tested (--all runs everything)"; exit 0; }

echo "== swift build (review app) =="
swift build --package-path app

echo "== python tests (unit + goldens + xmeml/otio structural + server RPC) =="
FAILED=""
for t in $([ -n "$ENGINE" ] && ls tests/test_*.py || grep -lE "app/|['\"]app['\"]" tests/test_*.py); do
  echo "-- $t"
  uv run python "$t" || FAILED="$FAILED $t"
done

echo "== engine module self-checks =="
[ -z "${ENGINE-1}" ] || for m in store edits lexicon review audit qa numerals pacing scorer; do
  uv run python -m "graycut.$m"
done

echo "== native app self-checks =="
mkdir -p /private/tmp/claude-501
wanted() { case ${APP-1}$1 in 1*|--blank-selfcheck|--broll-selfcheck|--chat-selfcheck|--screen-text-selfcheck|--sequence-selfcheck|--setup-checklist-selfcheck) ;; *) return 1 ;; esac; }
selfcheck() { ! wanted "$1" || lockf -k -t 1800 /private/tmp/claude-501/thegraycut-selfcheck.lock ./app/.build/debug/thegraycut "$@"; }
selfcheck --run-ownership-selfcheck
selfcheck --edit-pipeline-selfcheck
selfcheck --sequence-selfcheck
RUN_FAILURE_SCRATCH=$(mktemp -d)
cleanup_selfchecks() {
  if [ "$?" -eq 0 ]; then rm -rf "$RUN_FAILURE_SCRATCH"; else echo "Native selfcheck evidence kept at $RUN_FAILURE_SCRATCH"; fi
}
trap cleanup_selfchecks EXIT
selfcheck --runfailure-selfcheck "$RUN_FAILURE_SCRATCH"
selfcheck --track-mix-selfcheck "$RUN_FAILURE_SCRATCH/track-mix"
selfcheck --playhead-selfcheck "$RUN_FAILURE_SCRATCH/playhead"
selfcheck --clip-fade-selfcheck "$RUN_FAILURE_SCRATCH/clip-fades"
selfcheck --track-look-selfcheck "$RUN_FAILURE_SCRATCH/track-look"
selfcheck --hdr-color-selfcheck "$RUN_FAILURE_SCRATCH/hdr-color"
selfcheck --mp4-export-selfcheck "$RUN_FAILURE_SCRATCH/mp4-export"
selfcheck --green-screen-selfcheck "$RUN_FAILURE_SCRATCH/green-screen"
selfcheck --look-still-selfcheck "$RUN_FAILURE_SCRATCH/look-still"
editor_selfcheck() { ! wanted "$1" || /usr/bin/perl -e 'alarm 60; exec @ARGV' lockf -k -t 30 /private/tmp/claude-501/thegraycut-selfcheck.lock ./app/.build/debug/thegraycut "$@"; }
editor_selfcheck --track-snap-selfcheck
editor_selfcheck --selection-selfcheck "$RUN_FAILURE_SCRATCH/selection"
editor_selfcheck --zoom-selfcheck "$RUN_FAILURE_SCRATCH/zoom"
editor_selfcheck --clip-motion-selfcheck "$RUN_FAILURE_SCRATCH/clip-motion"
editor_selfcheck --clip-motion-render-selfcheck "$RUN_FAILURE_SCRATCH/clip-motion-render"
editor_selfcheck --clipboard-selfcheck "$RUN_FAILURE_SCRATCH/clipboard"
editor_selfcheck --clipboard-selection-selfcheck
editor_selfcheck --clipboard-sequence-selfcheck
editor_selfcheck --tools-selfcheck "$RUN_FAILURE_SCRATCH/tools"
selfcheck --file-removal-selfcheck
selfcheck --ai-ui-selfcheck
selfcheck --chat-selfcheck
selfcheck --chats-state-selfcheck
selfcheck --redesign-selfcheck
selfcheck --broll-selfcheck
selfcheck --inset-selfcheck
selfcheck --screen-text-selfcheck "$RUN_FAILURE_SCRATCH/screen-text"
selfcheck --blank-selfcheck "$RUN_FAILURE_SCRATCH"
selfcheck --setup-checklist-selfcheck "$RUN_FAILURE_SCRATCH/setup-checklist"

# Score the auto-cut against the user's real Premiere edit. INFORMATIONAL ONLY:
# the reference reflects the editor's taste, not correctness, so this never gates
# the suite (|| true). Runs off the committed golden + reference fixtures (no media);
# the script (boundary-class split) is used when present, skipped otherwise.
echo ""
echo "== benchmark vs human edit (informational — taste, not correctness) =="
SCRIPT=$(uv run python -c "import json;print(json.load(open('fixtures/cmux/manifest.json'))['script_path'])" 2>/dev/null || true)
uv run python -m graycut.cli benchmark \
  --reference fixtures/cmux/reference-edit.xml \
  --golden fixtures/cmux/golden_segments.json \
  ${SCRIPT:+--script "$SCRIPT"} || echo "(benchmark skipped)"

echo ""
echo "== packaged engine smoke (skips unless make app was run) =="
PKG_PY="$PWD/dist/The Gray Cut.app/Contents/Resources/engine/python/bin/python3.12"
PKG_BIN="$PWD/dist/The Gray Cut.app/Contents/MacOS/thegraycut"
if [ -x "$PKG_PY" ]; then
  # 1) repo-independent handshake: bundled python from a foreign cwd (media-free)
  OUT=$(cd /tmp && printf '%s\n' \
    '{"jsonrpc":"2.0","id":1,"method":"initialize"}' \
    '{"jsonrpc":"2.0","id":2,"method":"shutdown"}' \
    | "$PKG_PY" -m graycut.cli serve | head -1)
  echo "$OUT" | grep -q '"serverInfo"' && echo "packaged handshake OK" \
    || { echo "packaged handshake FAILED: $OUT"; exit 1; }
  # 2) full pipeline through the BUNDLED engine: the packaged app's own --drive
  #    (project.open -> align -> composition -> edits -> export -> review/lexicon
  #    RPCs). Catches broken bundled imports (qa.py, pacing.py, torch/mlx) and
  #    pipeline/RPC regressions a handshake cannot. NOTE: warm ASR cache means
  #    transcribe() short-circuits (asr.py:49-51) — Whisper/Silero runtime is NOT
  #    exercised here; that's proven at build time by make-app.sh's runtime check
  #    (mlx eval + silero load) and optionally by the cold-ASR proof in the plan.
  if [ -f fixtures/cmux/manifest.json ] && [ -d .graycut-run/cache/asr ] \
     && uv run python - <<'PY'
import json, sys
from pathlib import Path
m = json.loads(Path("fixtures/cmux/manifest.json").read_text())
media = Path(m["media_dir"])
ok = Path(m["script_path"]).exists() and all(
    (media / f"{i}.mp4").exists() for i in range(1, m["take_count"] + 1))
sys.exit(0 if ok else 1)
PY
  then
    "$PKG_BIN" --drive && echo "packaged drive OK" \
      || { echo "packaged drive FAILED"; exit 1; }
  else
    echo "(packaged drive skipped — cmux media / warm cache not present)"
  fi
else
  echo "(skipped — no dist app; run make app)"
fi

echo ""
if [ -n "$FAILED" ]; then
  echo "FAILED python suites:$FAILED"
  exit 1
fi
if [ -n "${ENGINE-1}" ] && [ -n "${APP-1}" ]; then echo "ALL GREEN — regression suite passed."
else echo "PARTIAL RUN passed: only what this branch touches (--all runs everything)"; fi
