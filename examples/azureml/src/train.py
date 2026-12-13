"""Runs once Weirkey has scaled the GPU pool."""

import argparse
import json
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("--approval", type=Path)
request = json.loads((p.parse_args().approval / "request.json").read_text())
print(f"training on the larger GPU pool (Weirkey request {request['id']})")
