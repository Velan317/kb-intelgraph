#!/bin/sh
# Downloads the public NIST SP 800-82r3 PDF and rebuilds pages.json from it (neither is committed).
#   eval/manual/fetch.sh [OUT_DIR]        default OUT_DIR: ~/.cache/kb-eval-manual
# Needs: curl, shasum, pdftotext + pdfinfo (poppler), and a Python with pypdf (set PYTHON; default python3).
# The PDF is untrusted data: it goes into its own empty folder, is never opened by anything but pypdf and pdftotext,
# and Python runs isolated (-I) so nothing in that folder or the current one is imported.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
OUT=${1:-$HOME/.cache/kb-eval-manual}
PY=${PYTHON:-python3}
URL=https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-82r3.pdf
SHA=608f554514d381853e24e0b33123b7080fbd757826f460032690aade63394616  # the copy the questions were written against (2026-12-23)
mkdir -p "$OUT/source"
PDF="$OUT/source/nist-sp-800-82r3.pdf"
[ -f "$PDF" ] || curl -fsSL -A "kb-eval/1.0" -o "$PDF" "$URL"
GOT=$(shasum -a 256 "$PDF" | cut -d' ' -f1)
if [ "$GOT" != "$SHA" ]; then
  echo "the downloaded PDF differs from the one the questions were written against ($GOT); pages and answers may not match" >&2
  exit 1
fi
"$PY" -I "$HERE/tools/build_pages.py" "$PDF" "$OUT/pages.json"
echo "pages: $OUT/pages.json"
echo "score: python eval/requests/score.py --map-only --pages $OUT/pages.json --requests eval/manual/questions.json ..."
