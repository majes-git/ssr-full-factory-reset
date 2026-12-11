#!/bin/sh
# Build a self-contained zipapp: dist/ssr-full-factory-reset.pyz
# Only the Python standard library (and optionally 'requests', which is
# pre-installed on SSR) is needed at runtime, so no third-party code is bundled.
set -eu
cd "$(dirname "$0")"
PY=${PYTHON:-python3}
rm -rf build dist
mkdir -p build/app dist
cp -r src/ssr_full_factory_reset build/app/
find build/app -name '__pycache__' -type d -prune -exec rm -rf {} +
cat > build/app/__main__.py <<'PYEOF'
import sys
from ssr_full_factory_reset.cli import main
sys.exit(main())
PYEOF
"$PY" -m zipapp build/app -o dist/ssr-full-factory-reset.pyz -p "/usr/bin/env python3" -c
chmod 755 dist/ssr-full-factory-reset.pyz
( cd dist && sha256sum ssr-full-factory-reset.pyz > ssr-full-factory-reset.pyz.sha256 )
rm -rf build
echo "built dist/ssr-full-factory-reset.pyz"
