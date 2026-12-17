#!/usr/bin/env bash
# Fetch only reviewed public aggregate assets. No publication or cloud mutation.
set -euo pipefail
: "${GH_TOKEN:?GitHub read token required}"
: "${ALLIN_V3_MANIFEST_SHA256:?Set the reviewed assets-v3 manifest SHA256 repo variable before CI can pass}"
if [[ ! "$ALLIN_V3_MANIFEST_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
  echo '::error::ALLIN_V3_MANIFEST_SHA256 must pin a reviewed 64-character SHA256'; exit 1
fi
bundle=$(mktemp -d "${RUNNER_TEMP:-/tmp}/allin-v3-assets.XXXXXX")
trap 'rm -rf "$bundle"' EXIT
# Check the manifest pin before trusting the file inventory from a release.
gh release download assets-v3 -p release_manifest.json -D "$bundle"
python - "$bundle/release_manifest.json" "$ALLIN_V3_MANIFEST_SHA256" <<'PY'
import hashlib,sys
assert hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest()==sys.argv[2], 'reviewed manifest SHA256 mismatch'
PY
for name in blueprint_final_v3.db abstraction.json postflop_centroids_flop.npz postflop_centroids_turn.npz postflop_centroids_river.npz postflop_table_flop.npz postflop_table_turn.npz model_population.json jam_read.json; do
  gh release download assets-v3 -p "$name" -D "$bundle"
done
python backend/bot/scripts/prepare_v3_release.py install --bundle "$bundle" \
  --manifest-sha256 "$ALLIN_V3_MANIFEST_SHA256" --bot-root backend/bot
