"""Tests for online-dqm-histos, on ROOT files written here with uproot.

    pip install -e 'mcp/online-dqm-histos[test]'
    pytest mcp/online-dqm-histos/tests

Set ONLINE_DQM_SAMPLES to a folder of real Mu2eHistos_Run<N>.root files to also
run the checks against real data (TProfile, TProfile2D, CaloDQM layout).
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import numpy as np
import pytest
import uproot

from online_dqm_histos import server
from online_dqm_histos.histos import HistoError, Store, compare, plot_png, summarize

PNG = b"\x89PNG\r\n\x1a\n"


def _write_run(folder: Path, run: int, scale: float = 1.0, shift: float = 0.0) -> Path:
    rng = np.random.default_rng(run)
    path = folder / f"Mu2eHistos_Run{run}.root"
    with uproot.recreate(path) as f:
        x = rng.normal(100 + shift, 10, int(5000 * scale))
        f["Mu2eHistos/crv/h1_tdc/h1_tdc"] = np.histogram(x, bins=50, range=(0, 200))
        f["Mu2eHistos/crv/h2_channels/h2_channels"] = np.histogram2d(
            rng.integers(0, 64, 2000), rng.integers(0, 31, 2000), bins=(64, 31), range=((-0.5, 63.5), (-0.5, 30.5)))
        f["Mu2eHistos/CaloDQM/Shifter/h_empty"] = np.histogram([], bins=10, range=(0, 10))
        f["Mu2eHistos/crv/graphs/g_rate"] = uproot.as_TGraph(
            {"x": np.arange(20.0), "y": np.linspace(50, 60, 20) * scale})
        # a second histogram whose name ends like the first: resolving "tdc" must be ambiguous-safe
        f["Mu2eHistos/crv/h1_tdc2/h1_tdc2"] = np.histogram(x, bins=50, range=(0, 200))
    return path


@pytest.fixture()
def folder(tmp_path: Path) -> Path:
    _write_run(tmp_path, 126001)
    _write_run(tmp_path, 126002, shift=20)
    with uproot.recreate(tmp_path / "Mu2eHistos_Run126003.root") as f:  # a run without DQM output
        f.mkdir("Mu2eHistos")
    (tmp_path / "notes.txt").write_text("not a run file")
    (tmp_path / "Mu2eHistos_Run126004.root.tmp").write_text("half written")
    return tmp_path


@pytest.fixture()
def store(folder: Path) -> Store:
    return Store(folder)


# --- files ---------------------------------------------------------------------------

def test_runs_newest_first_and_empty_flag(store):
    runs = store.runs()
    assert [r.run for r in runs] == [126003, 126002, 126001]
    assert store.is_empty(runs[0]) and not store.is_empty(runs[1])


def test_default_run_is_newest_with_histograms(store):
    assert store.run_file(None).run == 126002


@pytest.mark.parametrize("run", [0, -5, True, "126001", 1.5])
def test_bad_run_numbers_refused(store, run):
    with pytest.raises(HistoError):
        store.run_file(run)


def test_unknown_run_names_newest(store):
    with pytest.raises(HistoError, match="newest run there: 126003"):
        store.run_file(99)


def test_symlink_out_of_folder_refused(tmp_path, folder):
    outside = tmp_path.parent / "elsewhere"
    outside.mkdir(exist_ok=True)
    _write_run(outside, 777)
    (folder / "Mu2eHistos_Run777.root").symlink_to(outside / "Mu2eHistos_Run777.root")
    assert 777 not in [r.run for r in Store(folder).runs()]  # links are not listed at all


# --- objects -------------------------------------------------------------------------

def test_list_objects_and_filter(store):
    _, rows = store.list_objects(126001)
    names = {r["name"] for r in rows}
    assert "Mu2eHistos/crv/h1_tdc/h1_tdc" in names and "Mu2eHistos/crv/graphs/g_rate" in names
    assert all(r["class"] != "TDirectory" for r in rows)
    _, only = store.list_objects(126001, "SHIFTER")
    assert [r["name"] for r in only] == ["Mu2eHistos/CaloDQM/Shifter/h_empty"]


def test_empty_run_lists_nothing(store):
    assert store.list_objects(126003)[1] == []


@pytest.mark.parametrize("item,full", [
    ("Mu2eHistos/crv/h1_tdc/h1_tdc", "Mu2eHistos/crv/h1_tdc/h1_tdc"),
    ("crv/h1_tdc", "Mu2eHistos/crv/h1_tdc/h1_tdc"),           # folder of its own name collapsed
    ("h1_tdc", "Mu2eHistos/crv/h1_tdc/h1_tdc"),               # not confused with h1_tdc2
    ("g_rate", "Mu2eHistos/crv/graphs/g_rate"),
])
def test_resolve_names(store, item, full):
    assert store.read(126001, item)[1] == full


def test_resolve_unknown_suggests(store):
    with pytest.raises(HistoError, match="names containing it"):
        store.read(126001, "tdc")


def test_summaries(store):
    _, _, cls, h1 = store.read(126001, "h1_tdc")
    s = summarize(h1, cls)
    assert s["entries"] > 0 and 95 < s["mean"] < 105 and 8 < s["std"] < 12 and s["highest_bins"]
    _, _, cls, h2 = store.read(126001, "h2_channels")
    s = summarize(h2, cls)
    assert s["bins"] == [64, 31] and s["sum_in_range"] == 2000 and s["highest_cells"]
    _, _, cls, g = store.read(126001, "g_rate")
    s = summarize(g, cls)
    assert s["points"] == 20 and s["last_point"] == [19.0, 60.0]
    _, _, cls, e = store.read(126001, "h_empty")
    assert summarize(e, cls)["empty"] is True


def test_compare_shapes(store):
    a = store.read(126001, "h1_tdc")
    same = store.read(126001, "h1_tdc2")
    shifted = store.read(126002, "h1_tdc")
    assert compare(a[3], a[2], same[3], same[2])["chi2_per_ndf"] == 0
    c = compare(a[3], a[2], shifted[3], shifted[2])
    assert c["compared"] and c["chi2_per_ndf"] > 10
    h2 = store.read(126001, "h2_channels")
    assert compare(h2[3], h2[2], h2[3], h2[2])["compared"] is False


@pytest.mark.parametrize("item", ["h1_tdc", "h2_channels", "g_rate", "h_empty"])
def test_plots_are_png(store, item):
    _, name, cls, obj = store.read(126001, item)
    ref = store.read(126002, name)
    png = plot_png(obj, cls, f"run 126001: {name}", logy=True, ref=ref[3], ref_cls=ref[2], ref_label="run 126002")
    assert png.startswith(PNG) and 5_000 < len(png) < 300_000


# --- the MCP tools -------------------------------------------------------------------

@pytest.fixture()
def tools(folder):
    server._state["store"] = Store(folder)
    return server


def _call(name: str, args: dict):
    return asyncio.run(server.mcp.call_tool(name, args))


def _blocks(result):
    """call_tool's content blocks, whatever tuple/list shape this SDK version returns."""
    if isinstance(result, tuple):
        result = result[0]
    return getattr(result, "content", result)


def test_tool_list_runs(tools):
    out = tools.list_runs(include_empty=False)
    assert [r["run"] for r in out["runs"]] == [126002, 126001] and out["files_total"] == 3
    everything = tools.list_runs(limit=1)
    assert everything["runs"] == [{**everything["runs"][0], "run": 126003, "empty": True}]


def test_tool_plot_returns_text_and_image_content(tools):
    blocks = _blocks(_call("plot_histogram", {"item": "crv/h1_tdc", "run": 126002, "reference_run": 126001}))
    kinds = [b.type for b in blocks]
    assert kinds == ["text", "image"], kinds
    caption = json.loads(blocks[0].text)
    assert caption["run"] == 126002 and caption["reference"]["run"] == 126001 and caption["reference"]["compared"]
    mime = getattr(blocks[1], "mime_type", None) or getattr(blocks[1], "mimeType", None)
    assert mime == "image/png" and len(blocks[1].data) > 1000


def test_tool_errors_are_words(tools):
    with pytest.raises(Exception, match="no DQM file for run 5"):
        _call("get_histogram", {"item": "h1_tdc", "run": 5})


def test_tool_names():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert names == {"list_runs", "list_histograms", "get_histogram", "plot_histogram", "get_server_info"}


def test_refuses_open_bind_without_auth(monkeypatch):
    monkeypatch.setattr(server.mcp.settings, "auth", None, raising=False)
    with pytest.raises(SystemExit, match="refusing to serve"):
        server.main(["--host", "0.0.0.0", "--data-dir", "/nonexistent"])


# --- real files, when present ----------------------------------------------------------

SAMPLES = os.environ.get("ONLINE_DQM_SAMPLES")


@pytest.mark.skipif(not SAMPLES or not Path(SAMPLES).is_dir(), reason="ONLINE_DQM_SAMPLES not set")
def test_real_files_every_object_summarises_and_plots():
    st = Store(SAMPLES)
    run = st.run_file(None).run
    _, rows = st.list_objects(run)
    assert rows
    for row in rows:
        _, name, cls, obj = st.read(run, row["name"])
        s = summarize(obj, cls)
        assert s["class"] == cls
        assert plot_png(obj, cls, name).startswith(PNG), name
