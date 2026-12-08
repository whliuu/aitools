"""online-dqm-histos: Online DQM histograms of the running DAQ as an MCP server.

Reads the per-run ROOT files the online DQM art jobs write
(``Mu2eHistos_Run<N>.root``, on mu2e-dl-01 in /data/DAQ/DQM) and returns
summaries and PNG plots. A plot comes back as MCP ImageContent next to a text
caption with the numbers: hep-genesis shows the image as a figure in the chat,
and a model that cannot see images still has the numbers.

    online-dqm-histos --data-dir /data/DAQ/DQM --host 0.0.0.0 --port 8104

Read-only. A file is chosen by run number only and an object only among the
keys that file lists; no caller-given path is ever opened. Serving beyond
localhost needs mikey auth (MIKEY_KEYS_FILE).
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import ipaddress
import json
import logging
import os
import socket
import sys
from pathlib import Path
from typing import Any

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image

from online_dqm_histos.histos import HistoError, Store, compare, plot_png, summarize

LOG = logging.getLogger("online_dqm_histos")
DEFAULT_DIR = "/data/DAQ/DQM"
DEFAULT_PORT = 8104
MAX_CONCURRENT = 4  # this runs on a DAQ machine: a few calls at a time, never 40

INSTRUCTIONS = """Online DQM histograms: the per-run ROOT files the online DQM art jobs of the running
Mu2e DAQ write at the end of each run (Mu2eHistos_Run<N>.root). This is Online DQM, not the
Offline DQM of processed data (the dqm and dqm-assistant servers).

Start with list_runs (newest first; "empty" runs have no histograms) and list_histograms
(names under Mu2eHistos/<subsystem>/: CaloDQM/Shifter holds the calorimeter plots meant for
shifters, crv/ the CRV ones). Leave run out to mean the newest run with histograms.
get_histogram returns numbers only; plot_histogram returns a PNG the user sees in the chat
plus the same numbers as text, optionally with a reference run overlaid (1D) and a shape
comparison. Give names as listed, or a unique ending such as "crv/h1_channels" or
"h_occ_board_norm". A histogram with entries 0 is empty in that run: say so, it is not an error.
A run's file appears only when the run ends, so the run in progress has none yet."""


# --- auth -------------------------------------------------------------------------

_AUTH_OFF_BECAUSE: str | None = None


def _auth_kwargs() -> dict:
    """mikey bearer-token auth, as every HTTP MCP in aitools turns it on. An
    environment variable, not a flag: MCPServer is built at import time. A
    missing keys file is refused here rather than handed to mikey, which would
    create an empty one and 401 every request."""
    global _AUTH_OFF_BECAUSE
    path = os.environ.get("MIKEY_KEYS_FILE")
    if not path:
        _AUTH_OFF_BECAUSE = "MIKEY_KEYS_FILE is not set"
        return {}
    if not Path(path).is_file():
        _AUTH_OFF_BECAUSE = f"MIKEY_KEYS_FILE={path} does not exist"
        return {}
    try:
        from mikey import build_auth_kwargs
    except ImportError as e:
        _AUTH_OFF_BECAUSE = f"the mikey package is not installed ({e})"
        return {}
    return build_auth_kwargs()


# --- server -------------------------------------------------------------------------

@contextlib.asynccontextmanager
async def _lifespan(_server):
    """Bound the SDK's worker threads (anyio's default is 40): every tool here
    reads a file and may draw a figure."""
    limiter = anyio.to_thread.current_default_thread_limiter()
    limiter.total_tokens = _state["max_concurrent"]
    yield


mcp = MCPServer("online-dqm-histos", instructions=INSTRUCTIONS, lifespan=_lifespan, **_auth_kwargs())
_state: dict[str, Any] = {"store": Store(os.environ.get("ONLINE_DQM_DIR", DEFAULT_DIR)),
                          "max_concurrent": MAX_CONCURRENT}


def store() -> Store:
    return _state["store"]


def _tool_errors(fn):
    """A HistoError is the caller's mistake (no such run or histogram): a tool
    error in words, not a traceback."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except HistoError as e:
            raise ToolError(str(e)) from e
    return wrapper


@mcp.tool()
@_tool_errors
def list_runs(limit: int = 20, min_run: int | None = None, max_run: int | None = None,
              include_empty: bool = True) -> dict:
    """Runs with an Online DQM file, newest first: run, when the file was written (UTC), size,
    and empty (the file holds no histogram: a run without DQM output)."""
    runs = store().runs()
    total = len(runs)
    if min_run is not None:
        runs = [r for r in runs if r.run >= min_run]
    if max_run is not None:
        runs = [r for r in runs if r.run <= max_run]
    limit = max(1, min(int(limit), 500))
    out = []
    for r in runs:  # newest first; stop once enough are found, so old files are never opened
        empty = store().is_empty(r)
        if include_empty or not empty:
            out.append(r.as_dict(empty))
            if len(out) == limit:
                break
    return {"runs": out, "files_total": total}


@mcp.tool()
@_tool_errors
def list_histograms(run: int | None = None, contains: str = "") -> dict:
    """The histograms and graphs in one run's file (default: the newest run with histograms),
    with class, title and entries. ``contains`` filters on name or title, case-insensitive,
    e.g. "crv", "shifter", "occupancy"."""
    rf, rows = store().list_objects(run, contains)
    return {"run": rf.run, "histograms": rows, "count": len(rows)}


@mcp.tool()
@_tool_errors
def get_histogram(item: str, run: int | None = None) -> dict:
    """Numbers for one histogram, no image: entries, range, mean/std, under/overflow, empty
    bins, the highest bins (or cells), for a profile the per-bin means; for a graph its
    points' range and last point."""
    rf, name, cls, obj = store().read(run, item)
    return {"run": rf.run, "name": name, **summarize(obj, cls)}


@mcp.tool()
@_tool_errors
def plot_histogram(item: str, run: int | None = None, reference_run: int | None = None,
                   log_scale: bool = False) -> list:
    """A PNG of one histogram (shown to the user in the chat) and its numbers as text.
    ``reference_run`` overlays the same histogram from another run (1D histograms and
    graphs; scaled to this one's area) and adds a shape comparison. ``log_scale`` puts the
    y axis (the colour scale for 2D) on a log scale."""
    rf, name, cls, obj = store().read(run, item)
    caption: dict[str, Any] = {"run": rf.run, "name": name, **summarize(obj, cls)}
    ref = ref_cls = ref_label = None
    if reference_run is not None:
        rrf, _, ref_cls, ref = store().read(reference_run, name)
        ref_label = f"run {rrf.run}"
        caption["reference"] = {"run": rrf.run, **compare(obj, cls, ref, ref_cls)}
    png = plot_png(obj, cls, f"run {rf.run}: {name}", logy=log_scale, ref=ref, ref_cls=ref_cls,
                   ref_label=ref_label)
    return [json.dumps(caption), Image(data=png, format="png")]


@mcp.tool()
def get_server_info() -> dict:
    """Where the files are read from and how this server runs."""
    s = store()
    try:
        runs = s.runs()
        newest = runs[0].run if runs else None
        count = len(runs)
    except HistoError as e:
        newest, count = None, str(e)
    return {"server": "online-dqm-histos", "data_dir": str(s.root), "files": count, "newest_run": newest,
            "host": socket.getfqdn(), "auth": "mikey" if mcp.settings.auth else f"off ({_AUTH_OFF_BECAUSE})",
            "max_concurrent_calls": _state["max_concurrent"]}


# --- main ---------------------------------------------------------------------------

def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="online-dqm-histos", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data-dir", default=os.environ.get("ONLINE_DQM_DIR", DEFAULT_DIR),
                   help=f"folder of Mu2eHistos_Run<N>.root files (default {DEFAULT_DIR}, or $ONLINE_DQM_DIR)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--max-concurrent", type=int, default=MAX_CONCURRENT,
                   help="tool calls that may run at once (default %(default)s)")
    p.add_argument("--stdio", action="store_true", help="serve over stdio instead of HTTP")
    p.add_argument("--check", action="store_true", help="read the folder, print what is there, and exit")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=os.environ.get("ONLINE_DQM_LOG_LEVEL", "INFO"), stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = _parse_args(argv)
    _state["store"] = Store(args.data_dir)
    _state["max_concurrent"] = max(1, args.max_concurrent)
    if args.check:
        print(json.dumps(get_server_info(), indent=2))
        return
    if args.stdio:
        mcp.run(transport="stdio")
        return
    if not mcp.settings.auth and not _loopback(args.host):
        sys.exit(f"refusing to serve on {args.host} without auth: {_AUTH_OFF_BECAUSE}. "
                 "Set MIKEY_KEYS_FILE, or bind --host 127.0.0.1.")
    LOG.info("online-dqm-histos on %s:%s, data %s, auth %s", args.host, args.port, args.data_dir,
             "mikey" if mcp.settings.auth else "off (loopback only)")
    mcp.run(transport="streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
