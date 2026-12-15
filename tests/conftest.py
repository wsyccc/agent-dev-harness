import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Isolate the suite from the machine's configuration: no `.env` at the checkout root and no
# HARNESS_* values from the developer's shell may change what the tests see. Tests that need a
# value set it themselves (monkeypatch.setenv or an explicit env for a subprocess).
for _k in [k for k in os.environ if k.startswith("HARNESS_")]:
    del os.environ[_k]
os.environ["HARNESS_ENV_FILE"] = os.devnull
