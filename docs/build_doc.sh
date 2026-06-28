#!/usr/bin/env bash
# Regenerate the design deliverable from tracked sources.
#
#   bash docs/build_doc.sh
#
# Pipeline:
#   1. Render the Mermaid sources in diagrams/src/ to PNGs in diagrams/.
#   2. Convert docs/solution_design.md to the committed .docx via Pandoc.
#
# Requires: pandoc, and Node (npx fetches mermaid-cli on demand for the diagrams).
# Pandoc's default reference styling is used (Title / Heading / Table / Compact /
# VerbatimChar), matching how the deliverable was originally produced.
set -euo pipefail
cd "$(dirname "$0")/.."

bash diagrams/src/render.sh

pandoc docs/solution_design.md \
  --resource-path=docs \
  -o Abandoned_Cart_Recovery_Solution_Design.docx

echo "Built Abandoned_Cart_Recovery_Solution_Design.docx"
