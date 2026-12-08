"""python -m room [--config room.toml] [--data data] [--port 8765]"""

import argparse
import os

import uvicorn

ap = argparse.ArgumentParser(description=__doc__)
ap.add_argument("--config", default=None)
ap.add_argument("--data", default=None)
ap.add_argument("--port", type=int, default=8765)
args = ap.parse_args()
if args.config:
    os.environ["ROOM_CONFIG"] = os.path.abspath(args.config)
if args.data:
    os.environ["ROOM_DATA"] = os.path.abspath(args.data)
uvicorn.run("room.server:app", host="127.0.0.1", port=args.port, log_level="warning")
