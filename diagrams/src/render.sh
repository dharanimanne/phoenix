#!/usr/bin/env bash
# Render the committed Mermaid sources to the PNGs in diagrams/.
# Requires Node; uses npx to fetch mermaid-cli on demand (first run downloads Chromium).
#
#   bash diagrams/src/render.sh
#
set -euo pipefail
cd "$(dirname "$0")"
OUT=".."

render() {
  # render <source-basename> <output-basename>
  npx -y @mermaid-js/mermaid-cli -i "$1.mmd" -o "$OUT/$2.png" -b white -s 2
}

render component  component_diagram
render flow       flow_diagram
render sequence   sequence_diagram
render production production_diagram

echo "Rendered: component_diagram.png, flow_diagram.png, sequence_diagram.png, production_diagram.png"
