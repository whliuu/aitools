"""Online DQM histogram files: find them, read one object, summarise it, plot it.

The online DQM art jobs write one ROOT file per run, ``Mu2eHistos_Run<N>.root``,
into one folder (on mu2e-dl-01: /data/DAQ/DQM), at the end of the run. Inside,
``Mu2eHistos/<subsystem>/...`` holds TH1/TH2, TProfile/TProfile2D and TGraph
objects. A run with no DQM output leaves a file of a few hundred bytes with
only the top folder.

Nothing here writes, and nothing opens a path a caller gave: a file is chosen
by run number only, and an object only among the keys that file lists.
Plain Python + uproot + numpy + matplotlib (Agg, object API, no pyplot), so it
runs without ROOT and is safe to call from several threads.
"""

from __future__ import annotations

import io
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

FILE_RE = re.compile(r"^Mu2eHistos_Run(\d+)\.root$")
# A file this small holds no histogram (the DAQ's empty runs are 760 bytes);
# a bigger one is opened to see whether it lists any.
SURELY_EMPTY_BYTES = 1024
TOP_N = 5


class HistoError(ValueError):
    """A request that cannot be answered, in words for the caller."""


@dataclass(frozen=True)
class RunFile:
    run: int
    path: Path
    size: int
    mtime: float

    def as_dict(self, empty: bool | None = None) -> dict[str, Any]:
        out = {
            "run": self.run,
            "written": datetime.fromtimestamp(self.mtime, timezone.utc).isoformat(timespec="seconds"),
            "bytes": self.size,
        }
        if empty is not None:
            out["empty"] = empty
        return out


class Store:
    """The folder of run files."""

    def __init__(self, root: str | os.PathLike):
        self.root = Path(root).resolve()
        self._empty: dict[tuple[str, int, float], bool] = {}  # (name, size, mtime) -> empty

    def is_empty(self, rf: RunFile) -> bool:
        """True when the file lists no histogram or graph (a run without DQM
        output). Cached per file version; an unreadable file counts as empty."""
        if rf.size < SURELY_EMPTY_BYTES:
            return True
        key = (rf.path.name, rf.size, rf.mtime)
        if key not in self._empty:
            try:
                with self._open(rf) as f:
                    self._empty[key] = not self._objects(f)
            except HistoError:
                return True  # half written or corrupt: not cached, it may be complete next time
        return self._empty[key]

    # --- files -------------------------------------------------------------

    def runs(self) -> list[RunFile]:
        """Every run file, newest run first."""
        out = []
        try:
            entries = list(os.scandir(self.root))
        except OSError as e:
            raise HistoError(f"cannot read the DQM folder {self.root}: {e.strerror}") from e
        for e in entries:
            m = FILE_RE.match(e.name)
            if not m or not e.is_file(follow_symlinks=False):
                continue
            st = e.stat(follow_symlinks=False)
            out.append(RunFile(int(m.group(1)), Path(e.path), st.st_size, st.st_mtime))
        return sorted(out, key=lambda r: r.run, reverse=True)

    def run_file(self, run: int | None) -> RunFile:
        """The file of ``run``; with None, the newest run that has histograms."""
        runs = self.runs()
        if run is None:
            for r in runs:
                if not self.is_empty(r):
                    return r
            raise HistoError(f"no run file with histograms in {self.root}")
        if not isinstance(run, int) or isinstance(run, bool) or run <= 0:
            raise HistoError(f"run must be a positive run number, not {run!r}")
        for r in runs:
            if r.run == run:
                if r.path.resolve().parent != self.root:  # never follow a link out of the folder
                    raise HistoError(f"run {run}: its file is not in {self.root}")
                return r
        newest = runs[0].run if runs else None
        raise HistoError(f"no DQM file for run {run} in {self.root}" +
                         (f" (newest run there: {newest})" if newest else ""))

    # --- objects -----------------------------------------------------------

    @staticmethod
    def _open(rf: RunFile):
        import uproot

        try:
            return uproot.open(rf.path)
        except Exception as e:
            raise HistoError(f"run {rf.run}: cannot read {rf.path.name}: {e}") from e

    @staticmethod
    def _objects(f) -> dict[str, str]:
        """name (without ;cycle) -> class, histograms and graphs only."""
        out = {}
        for key, cls in f.classnames().items():
            if cls == "TDirectory" or not (cls.startswith(("TH1", "TH2", "TProfile", "TGraph"))):
                continue
            out[key.rsplit(";", 1)[0]] = cls
        return out

    def list_objects(self, run: int | None, contains: str = "") -> tuple[RunFile, list[dict[str, Any]]]:
        rf = self.run_file(run)
        with self._open(rf) as f:
            objs = self._objects(f)
            needle = contains.lower().strip()
            rows = []
            for name, cls in sorted(objs.items()):
                obj = f[name]
                title = _title(obj)
                if needle and needle not in name.lower() and needle not in title.lower():
                    continue
                rows.append({"name": name, "class": cls, "title": title, "entries": _entries(obj, cls)})
        return rf, rows

    def resolve(self, f, item: str) -> tuple[str, str]:
        """The full name of ``item`` in an open file: the exact name, or the one
        name that ends with it (``crv/h1_channels``, ``h_occ_board_norm``)."""
        objs = self._objects(f)
        item = item.strip().strip("/").rsplit(";", 1)[0]
        if not item:
            raise HistoError("item is empty: give a histogram name from list_histograms")
        if item in objs:
            return item, objs[item]
        # CRV puts each histogram in a folder of its own name (crv/h1_tdc/h1_tdc):
        # crv/h1_tdc means that one too.
        hits = [n for n in objs
                if any(a == item or a.endswith("/" + item) for a in (n, _collapse(n)))]
        if len(hits) == 1:
            return hits[0], objs[hits[0]]
        if not hits:
            near = [n for n in objs if item.lower() in n.lower()][:10]
            raise HistoError(f"no histogram {item!r} in this file" +
                             (f"; names containing it: {near}" if near else "; see list_histograms"))
        raise HistoError(f"{item!r} matches {len(hits)} histograms, give the full name: {hits[:10]}")

    def read(self, run: int | None, item: str) -> tuple[RunFile, str, str, Any]:
        rf = self.run_file(run)
        with self._open(rf) as f:
            name, cls = self.resolve(f, item)
            return rf, name, cls, f[name]


# --- reading objects --------------------------------------------------------------

def _collapse(name: str) -> str:
    """``a/b/x/x`` -> ``a/b/x``: a histogram in a folder of its own name."""
    parts = name.split("/")
    if len(parts) >= 2 and parts[-1] == parts[-2]:
        parts = parts[:-1]
    return "/".join(parts)


def _member(obj: Any, name: str, default: Any = None) -> Any:
    try:
        return obj.member(name)
    except Exception:  # noqa: BLE001 - uproot raises KeyError-likes per class
        return default


_TLATEX = {"#times": "\u00d7", "#Delta": "\u0394", "#delta": "\u03b4", "#mu": "\u03bc",
           "#sigma": "\u03c3", "#pm": "\u00b1", "#chi": "\u03c7"}


def _text(s: str | None) -> str:
    """ROOT TLatex markup in titles (#times, #Deltat) as plain text."""
    s = s or ""
    for k, v in _TLATEX.items():
        s = s.replace(k, v)
    return s


def _title(obj: Any) -> str:
    return _text(_member(obj, "fTitle", ""))


def _axis_title(obj: Any, axis: str) -> str:
    ax = _member(obj, f"f{axis.upper()}axis")
    return _text(_member(ax, "fTitle", "")) if ax is not None else ""


def _entries(obj: Any, cls: str) -> float:
    if cls.startswith("TGraph"):
        return float(len(obj.values(axis="x")))
    return float(_member(obj, "fEntries", 0.0) or 0.0)


def _r(x: float, nd: int = 4) -> float | None:
    if x is None or not math.isfinite(x):
        return None
    return float(f"{x:.{nd}g}")


def _hist1d(obj: Any) -> tuple[np.ndarray, np.ndarray, float, float]:
    """(values, edges, underflow, overflow); values are bin contents, or bin
    means for a TProfile."""
    vals = np.asarray(obj.values(flow=True), dtype=float)
    edges = np.asarray(obj.axis().edges(), dtype=float)
    return vals[1:-1], edges, float(vals[0]), float(vals[-1])


def summarize(obj: Any, cls: str) -> dict[str, Any]:
    """What a reader (or a model that cannot see the plot) needs from one object."""
    out: dict[str, Any] = {"class": cls, "title": _title(obj)}
    if cls.startswith("TGraph"):
        x = np.asarray(obj.values(axis="x"), dtype=float)
        y = np.asarray(obj.values(axis="y"), dtype=float)
        out.update(points=len(x), x_title=_axis_title(obj, "x"), y_title=_axis_title(obj, "y"))
        if len(x):
            out.update(x_range=[_r(x.min()), _r(x.max())], y_min=_r(y.min()), y_max=_r(y.max()),
                       y_mean=_r(y.mean()), last_point=[_r(x[-1]), _r(y[-1])])
        else:
            out["empty"] = True
        return out

    entries = _entries(obj, cls)
    out.update(entries=entries, x_title=_axis_title(obj, "x"), y_title=_axis_title(obj, "y"))
    if entries == 0:
        out["empty"] = True
        return out

    if cls.startswith(("TH2", "TProfile2D")):
        vals = np.asarray(obj.values(), dtype=float)  # [x, y]
        xe = np.asarray(obj.axis(0).edges(), dtype=float)
        ye = np.asarray(obj.axis(1).edges(), dtype=float)
        nz = vals != 0
        out.update(bins=[int(vals.shape[0]), int(vals.shape[1])],
                   x_range=[_r(xe[0]), _r(xe[-1])], y_range=[_r(ye[0]), _r(ye[-1])],
                   nonzero_cells=int(nz.sum()), cells=int(vals.size),
                   min=_r(vals[nz].min()) if nz.any() else 0.0, max=_r(vals.max()))
        if not cls.startswith("TProfile"):
            out["sum_in_range"] = _r(vals.sum(), 6)
        xc, yc = (xe[:-1] + xe[1:]) / 2, (ye[:-1] + ye[1:]) / 2
        flat = np.argsort(vals, axis=None)[::-1][:TOP_N]
        out["highest_cells"] = [{"x": _r(xc[i]), "y": _r(yc[j]), "value": _r(vals[i, j])}
                                for i, j in (np.unravel_index(k, vals.shape) for k in flat) if vals[i, j] != 0]
        return out

    vals, edges, under, over = _hist1d(obj)
    centers = (edges[:-1] + edges[1:]) / 2
    nz = vals != 0
    out.update(bins=len(vals), x_range=[_r(edges[0]), _r(edges[-1])],
               underflow=_r(under), overflow=_r(over), empty_bins=int((~nz).sum()))
    if nz.any():
        idx = np.flatnonzero(nz)
        out["filled_x_range"] = [_r(edges[idx[0]]), _r(edges[idx[-1] + 1])]
    if cls.startswith("TProfile"):
        # values are per-bin means of y; say which bins stand out
        filled = vals[nz]
        out.update(kind="profile: per-bin mean of y",
                   mean_of_bin_means=_r(filled.mean()) if filled.size else None,
                   lowest_bins=[{"x": _r(centers[i]), "mean": _r(vals[i])} for i in idx[np.argsort(vals[idx])][:TOP_N]]
                   if nz.any() else [],
                   highest_bins=[{"x": _r(centers[i]), "mean": _r(vals[i])}
                                 for i in idx[np.argsort(vals[idx])[::-1]][:TOP_N]] if nz.any() else [])
        return out
    total = vals.sum()
    if total > 0:
        mean = float((centers * vals).sum() / total)
        std = math.sqrt(max(0.0, float((vals * (centers - mean) ** 2).sum() / total)))
        out.update(sum_in_range=_r(total, 6), mean=_r(mean), std=_r(std))
    top = np.argsort(vals)[::-1][:TOP_N]
    out["highest_bins"] = [{"x": _r(centers[i]), "content": _r(vals[i])} for i in top if vals[i] != 0]
    return out


def compare(obj: Any, cls: str, ref: Any, ref_cls: str) -> dict[str, Any]:
    """Shape comparison of two 1D histograms with the same binning: each is
    normalised to unit area; chi2/ndf of the difference and the largest bin
    difference. Not a statistical verdict: a hint of where to look."""
    if cls.startswith(("TH2", "TProfile2D", "TGraph")) or ref_cls != cls:
        return {"compared": False, "why": "shape comparison is for 1D histograms of the same class"}
    a, ea, *_ = _hist1d(obj)
    b, eb, *_ = _hist1d(ref)
    if len(ea) != len(eb) or not np.allclose(ea, eb):
        return {"compared": False, "why": "the binning differs from the reference"}
    if cls.startswith("TProfile"):
        both = (a != 0) & (b != 0)
        if not both.any():
            return {"compared": False, "why": "no bin is filled in both"}
        d = a[both] - b[both]
        i = int(np.flatnonzero(both)[np.argmax(np.abs(d))])
        centers = (ea[:-1] + ea[1:]) / 2
        return {"compared": True, "mean_abs_diff_of_bin_means": _r(float(np.abs(d).mean())),
                "largest_diff": {"x": _r(centers[i]), "this": _r(a[i]), "reference": _r(b[i])}}
    sa, sb = a.sum(), b.sum()
    if sa <= 0 or sb <= 0:
        return {"compared": False, "why": "one of the two is empty"}
    pa, pb = a / sa, b / sb
    # variance of a normalised bin from its raw count: p/N
    var = pa / sa + pb / sb
    ok = var > 0
    chi2 = float(((pa - pb)[ok] ** 2 / var[ok]).sum())
    ndf = int(ok.sum()) - 1
    i = int(np.argmax(np.abs(pa - pb)))
    centers = (ea[:-1] + ea[1:]) / 2
    return {"compared": True, "normalised": True, "chi2_per_ndf": _r(chi2 / ndf) if ndf > 0 else None,
            "ndf": ndf, "largest_shape_diff": {"x": _r(centers[i]), "this_fraction": _r(pa[i]),
                                               "reference_fraction": _r(pb[i])}}


# --- plotting -----------------------------------------------------------------------

def plot_png(obj: Any, cls: str, label: str, *, logy: bool = False, ref: Any = None,
             ref_cls: str | None = None, ref_label: str | None = None) -> bytes:
    """A PNG of the object; with ``ref`` (1D only), the reference overlaid,
    scaled to this histogram's area."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.colors import LogNorm
    from matplotlib.figure import Figure

    fig = Figure(figsize=(8, 5), dpi=100)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot()
    title = _title(obj) or label
    ax.set_title(f"{label}\n{title}", fontsize=10)
    ax.set_xlabel(_axis_title(obj, "x"))
    ax.set_ylabel(_axis_title(obj, "y"))

    if cls.startswith("TGraph"):
        x = np.asarray(obj.values(axis="x"), dtype=float)
        y = np.asarray(obj.values(axis="y"), dtype=float)
        ax.plot(x, y, ".-" if len(x) < 300 else "-", lw=0.8, ms=3, label=label)
        if ref is not None and ref_cls == cls:
            ax.plot(np.asarray(ref.values(axis="x")), np.asarray(ref.values(axis="y")), "-", lw=0.8,
                    alpha=0.7, label=ref_label)
            ax.legend(fontsize=8)
        if logy:
            ax.set_yscale("log")
    elif cls.startswith(("TH2", "TProfile2D")):
        vals = np.asarray(obj.values(), dtype=float)
        xe, ye = np.asarray(obj.axis(0).edges()), np.asarray(obj.axis(1).edges())
        masked = np.ma.masked_where(vals == 0, vals)
        norm = LogNorm() if logy and (vals > 0).any() else None
        mesh = ax.pcolormesh(xe, ye, masked.T, norm=norm, cmap="viridis")
        fig.colorbar(mesh, ax=ax, label="mean" if cls.startswith("TProfile") else "entries")
    else:
        vals, edges, *_ = _hist1d(obj)
        if cls.startswith("TProfile"):
            centers = (edges[:-1] + edges[1:]) / 2
            nz = vals != 0
            ax.errorbar(centers[nz], vals[nz], yerr=np.asarray(obj.errors())[nz], fmt="o", ms=3,
                        lw=0.8, label=label)
            if ref is not None and ref_cls == cls:
                rv, *_ = _hist1d(ref)
                rnz = rv != 0
                ax.plot(centers[rnz], rv[rnz], "s", ms=3, alpha=0.6, label=ref_label)
                ax.legend(fontsize=8)
        else:
            ax.stairs(vals, edges, fill=False, lw=1.0, label=label)
            if ref is not None and ref_cls == cls:
                rv, re_, *_ = _hist1d(ref)
                if len(re_) == len(edges) and rv.sum() > 0 and vals.sum() > 0:
                    ax.stairs(rv * vals.sum() / rv.sum(), re_, lw=1.0, ls="--", alpha=0.8,
                              label=f"{ref_label} (scaled to this area)")
                    ax.legend(fontsize=8)
        if logy and (vals > 0).any():
            ax.set_yscale("log")
    if _entries(obj, cls) == 0:
        ax.text(0.5, 0.5, "empty in this run", transform=ax.transAxes, ha="center", va="center",
                fontsize=14, color="0.5")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    return buf.getvalue()
