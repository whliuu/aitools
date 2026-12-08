# online-dqm-histos

Read-only streamable-HTTP MCP server for **Online DQM histograms**: the per-run
ROOT files the online DQM art jobs of the running DAQ write at the end of each
run, `Mu2eHistos_Run<N>.root` (on mu2e-dl-01 in `/data/DAQ/DQM`). Shifters ask
for a plot in a chat; the plot comes back as an image the chat shows, with the
numbers beside it as text, so a model that cannot see images (gpt-oss) still
reasons from them.

This is Online DQM. Offline DQM (metrics and alarms from processed data) is
`../dqm` and dqm-assistant.

No ROOT: uproot reads the files, matplotlib draws them.

## Tools

| Tool | Returns |
|---|---|
| `list_runs(limit, min_run, max_run, include_empty)` | runs with a file, newest first: when written, size, `empty` (no histogram in it) |
| `list_histograms(run, contains)` | the TH1/TH2/TProfile/TProfile2D/TGraph objects of one run, with class, title, entries |
| `get_histogram(item, run)` | numbers only: entries, range, mean/std, under/overflow, empty bins, highest bins or cells, profile bin means, graph points |
| `plot_histogram(item, run, reference_run, log_scale)` | the same numbers as text **and a PNG** (MCP ImageContent); `reference_run` overlays that run (1D, scaled to this area) and adds a shape comparison |
| `get_server_info()` | folder, file count, newest run, auth |

`run` left out = the newest run with histograms. `item` = a name from
`list_histograms` or a unique ending of one (`crv/h1_channels`,
`h_occ_board_norm`); CRV's histogram-in-a-folder-of-its-own-name is understood.

## Safety

It runs on a DAQ machine, so it is deliberately narrow:

- Read-only. A file is chosen **by run number only**
  (`Mu2eHistos_Run<N>.root` in the configured folder; symlinks are not
  followed), and an object only among the keys that file lists. No caller
  string is ever used as a path.
- At most `--max-concurrent` (default 4) tool calls at once; the unit runs it
  at low CPU and I/O priority with a memory cap.
- Serving beyond localhost **requires** mikey auth (`MIKEY_KEYS_FILE`); without
  it the server refuses to start.

## Install on mu2e-dl-01 (as the account that will run it)

dl-01 has Python 3.9 and `mcp>=2` needs 3.10+, so let uv bring its own Python
(needs pypi.org and github.com, both reachable from dl-01):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh          # once, into ~/.local/bin
D=~/online-dqm-histos                                     # or wherever you keep services
uv venv --python 3.12 $D/venv
uv pip install --python $D/venv/bin/python \
  "online-dqm-histos @ git+https://github.com/Mu2e/aitools@<tag>#subdirectory=mcp/online-dqm-histos"
$D/venv/bin/online-dqm-histos --check --data-dir /data/DAQ/DQM   # prints file count and newest run
```

Keys: the online servers' mikey keys file (ask the online deployment's
owner for a copy, or `mikey generate` a key for the worker-01 hep-genesis and
put its plaintext in that deployment's token file). Then the unit:

```bash
mkdir -p ~/.config/systemd/user
sed "s|__INSTALL__|$D|g; s|__KEYS__|$HOME/.config/mikey/online-keys.json|g" \
  systemd/online-dqm-histos.service.example > ~/.config/systemd/user/online-dqm-histos.service
systemctl --user daemon-reload && systemctl --user enable --now online-dqm-histos
journalctl --user -u online-dqm-histos -f
```

## What it needs from the machine's admins

1. **Linger** for the account, so the unit survives logout:
   `loginctl enable-linger <user>` (root). Without it, a crontab `@reboot`
   line plus a periodic restart-if-down line is the root-free fallback.
2. **The port reachable from the online hep-genesis host.** On mu2e-dl-01 it
   already is (tested 2026-12-07: firewalld runs, but mu2e-worker-01 reached a
   test listener on 8104), so mikey auth is what keeps others out. On another
   host, test first: `python3 -m http.server 8104 --bind <host IP>` in an empty
   folder there, `curl http://<host>:8104/` from the client host.
3. **The online site lists it.** A direct entry in the online site's
   `servers.json` is enough (no registry needed):
   `{"name": "online-dqm-histos", "transport": "streamable-http",
   "url": "http://mu2e-dl-01.fnal.gov:8104/mcp", "auth": "mikey-online"}`,
   with dl-01 checking the online keys file, so the token worker-01 already
   sends works. A registry entry is optional (for other clients).

## Tests

```bash
pip install -e 'mcp/online-dqm-histos[test]'
pytest mcp/online-dqm-histos/tests
ONLINE_DQM_SAMPLES=~/dqm-samples pytest mcp/online-dqm-histos/tests   # also every object of real files
```
