# Viz Lab

Watch what a Linux container and the Docker Desktop VM do while you run something, and reproduce well-known
situations (page reclaim, OOM, throttling, inode exhaustion, DNS failures, ...) step by step.

Python 3 standard library only. Needs Docker Desktop. Some scenarios also use kind and kubectl (installed with
Homebrew after you confirm).

```
python3 vizlab.py              # http://localhost:8080
python3 vizlab.py -p 8090      # another port
python3 vizlab.py -c NAME      # start with a container already selected
```

The server listens on 127.0.0.1 only. Every POST needs the right Host and an `X-Memlab` header.

## Pages

**Monitor** reads the cgroup v2 files of the selected container and the `/proc` files of the Docker VM every 0.5 s
and draws them. The *Container* section is this container only; the *VM* section is what `vmstat` and `iostat`
print. Commands run with the box at the top (or with `run 'command'` inside the container) are marked on the
graphs and listed with the values that changed. A running command has a Stop button.

**Scenarios** lists reproducible situations. Opening one starts its container automatically (a stopped or killed one
is restarted) and starts recording; leaving it (*All scenarios* or opening another) cleans it up. Closing the tab does
not clean up. Then:

- Run the steps one at a time, or press **Run all steps**.
- Under each step, `repeat N x every S s` runs that step again and again. Next to *Run all steps*, `repeat all`
  repeats the whole scenario, with a pause between commands and between rounds. Progress ("run 2 of 3 · 1 left") is
  shown under the buttons. Repeats run while the page is open and stop when you leave the scenario.
- A step with a known length shows `running... 6 s / about 20 s`. A step that starts a background load shows how long
  the load keeps running, and its band in the graphs lasts that long.
- Charts a scenario is about carry a **Watch this** pill. **Watch this only** (Time machine card) hides the rest.
  Scenarios about OOM also show a per-process table (memory, `oom_score`, `oom_score_adj`).
- Each scenario explains what it **reproduces** and what the **problem** is, then the expected result.

Container charts include memory (anon/file/dirty), page reclaim, pgscan by source, page faults (minor/major), swap
in/out, CPU, throttling, disk, and PSI stall (some and full). The VM section has the matching `/proc` values.

**Recordings** lists every saved recording (`logs/*.jsonl`) with its container, start time, length and size.
Tick the ones you do not need and press *Delete selected*, or use the row's *Delete*. *View* opens a recording in
the Monitor page. The recording being written right now cannot be deleted.

## scenarios.json

Everything a scenario can run is declared in `scenarios.json`. Treat it like code: **host steps run on your
machine exactly as written**. Running a step sends only a scenario id and a step number, never a command, and the box at
the top runs commands inside the selected container only.

| field | meaning |
|---|---|
| `templates` | how the environment is made: image, `docker run` options, setup commands, or `kind` / `host-docker` |
| `id`, `title`, `category`, `summary` | what the list shows |
| `reproduces`, `problem` | what the scenario sets up, and what goes wrong |
| `focus` | chart titles to highlight with *Watch this* (`Processes (OOM score)` shows the process table) |
| `template` | one of the templates |
| `status` | `verified`, `from-docs` or `draft`. Informational; the page no longer shows it |
| `steps` | `desc`, `cmd`, `where` (`container` by default, or `host`). `{name}` becomes `memlab-<id>`. Optional `runs_for` (seconds the step keeps running, shown while it runs) and `background: true` (the step returns at once but its load keeps going for `runs_for` seconds) |
| `watch`, `expect`, `explain` | what to look at, what should happen, why |
| `cleanup` | extra undo commands. Removal of containers, networks and volumes is automatic |
| `extra_args`, `warn`, `vm_wide`, `vm_settings`, `disk_gb` | more `docker run` options, extra warnings, VM-wide effects, `/proc/sys/vm` values to set and restore, free Mac disk needed |

Anything that is privileged, VM-wide, installs software or sets VM kernel values asks for confirmation first.

Safety rules the server enforces:

- It removes only containers, networks and volumes that carry the label `memlab=1` **and** are named
  `memlab-<id>` or `memlab-<id>--something`. Name your own resources like that and label them.
- kind clusters are always named `memlab`, with their own kubeconfig in `work/`, so your other clusters are
  never touched.
- VM settings (`/proc/sys/vm/...`) are saved before they are changed and put back on Clean up.
- It refuses to start when the Mac has too little free disk (see below).

## Keep some free disk space

Docker Desktop's disk is a sparse file on your Mac. If the Mac runs out of space, writes inside the Docker VM
start to fail and Linux turns the VM's disk **read-only**: containers cannot write, and Docker cannot create or
remove containers. Free some space and restart Docker Desktop to recover.

### Editing a scenario in the page

Open a scenario and press **Edit**. You can change the title, category (a new name makes a new filter chip), summary,
reproduces, problem, what to watch, which charts to highlight, expected result, explanation and the steps. Saving writes `scenarios.json` (the previous copy is kept as
`scenarios.json.bak`) and clears that scenario's earlier step results.

The page can change only what runs **inside an ordinary container**: edit those commands, add steps, remove steps. It
cannot change a command that runs on your Mac, a template, `extra_args`, `vm_settings` or `cleanup`. Scenarios that run
privileged, in kind, or change VM-wide settings show their commands read-only. For those, edit `scenarios.json` itself.
Saving is refused while the environment is being set up or a step is running.

## If this folder is in iCloud Drive (Desktop)

When the Mac is low on space, macOS may keep only a placeholder of a file ("dataless"). A program started by launchd
cannot download it by default and fails with `Resource deadlock avoided`. `vizlab.py` turns the download on for
itself, and the auto-start entry (`~/Library/LaunchAgents/com.user.vizlab.plist`) turns it on before reading
`vizlab.py`. If you move the folder out of iCloud (for example to `~/workstation`), none of this is needed.
