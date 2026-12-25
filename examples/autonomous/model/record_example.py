"""Only for the freshly built synthetic example in an isolated environment."""

import json
from importlib.metadata import distribution
from pathlib import Path

from qa_autonomous.sdk.registry import fingerprint

package = distribution("meadow-observer")
pin = {
    "provider": "meadow",
    "role": "model",
    "version": "1.0.0",
    "distribution": "meadow-observer",
    "transport": "python",
    "entry": "meadow_observer:create",
    "sha256": fingerprint(package),
}
with Path("meadow.json").open("x") as output:
    json.dump({"apiVersion": "qa.autonomous/v1", "providers": {"model": "meadow"}, "pin": pin}, output)
