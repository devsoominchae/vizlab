#!/usr/bin/env python3
"""Viz Lab: graph a container's cgroup values and record them together with the commands you run.

    python3 vizlab.py                  # http://localhost:8080
    python3 vizlab.py -c <container>   # start with a given container
    (the "+ Container" button on the page can also create a new container with memory/swap/CPU limits)
"""
import argparse, json, os, re, shutil, subprocess, sys, threading, time, csv, io, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def allow_icloud_downloads():
    """This folder can live in an iCloud-synced Desktop. When the Mac is short on space, macOS keeps only a placeholder
    ("dataless" file) and downloads the content when a program reads it. A program started by launchd is not allowed to
    trigger that download by default, so reading index.html fails with 'Resource deadlock avoided'. Turn it on for us."""
    if sys.platform != "darwin":
        return
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        # setiopolicy_np(IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, IOPOL_SCOPE_PROCESS, IOPOL_MATERIALIZE_DATALESS_FILES_ON)
        libc.setiopolicy_np(3, 0, 2)
    except Exception:
        pass


def read_file(path, mode="r", tries=5):
    """Read a file of ours; a file that is still being downloaded from iCloud may fail for a moment, so retry."""
    for i in range(tries):
        try:
            with open(path, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
                return f.read()
        except OSError as e:
            if e.errno != 11 or i == tries - 1:  # EDEADLK: not available yet
                raise
            time.sleep(1 + i)


allow_icloud_downloads()

# Recording tool installed inside the container: run 'command'
RUN_SH = r'''#!/bin/sh
F=/tmp/marks.tsv
id=${MEMLAB_ID:-t$$-$(date +%s)}
unset MEMLAB_ID
line=$(printf '%s' "$*" | tr '\n\t' '  ')
printf '%s\tS\t%s\t\t%s\n' "$(date +%s.%N)" "$id" "$line" >> $F
echo $$ > "/tmp/run-$id.pid"   # lets Stop find this command's processes
trap : INT
sh=$(command -v bash || command -v sh)
"$sh" -c "$*"
rc=$?
rm -f "/tmp/run-$id.pid"
printf '%s\tE\t%s\t%s\t\n' "$(date +%s.%N)" "$id" "$rc" >> $F
exit $rc
'''

# Stop a command started by run: signal every process below its run script, but not the script itself,
# so run still records the end of the command (exit 143 for TERM, 137 for KILL).
STOP_SH = r'''id=$1; sig=$2
pf="/tmp/run-$id.pid"
[ -f "$pf" ] || exit 3
root=$(cat "$pf")
descend() {
  local d p pp   # recursive: keep each level's variables to itself
  for d in /proc/[0-9]*; do
    p=${d#/proc/}
    pp=$(sed -n 's/^PPid:[[:space:]]*//p' "$d/status" 2>/dev/null)
    [ "$pp" = "$1" ] && { descend "$p"; echo "$p"; }
  done
}
pids=$(descend "$root")
[ -n "$pids" ] || exit 4
kill -$sig $pids 2>/dev/null
exit 0'''

LOOP = r'''cd /sys/fs/cgroup || exit 1
n=0
while :; do
  echo "@t $(date +%s.%N)"
  grep -H "" memory.current memory.max memory.swap.current memory.stat memory.events memory.pressure cpu.stat cpu.pressure io.pressure io.stat pids.current /tmp/marks.tsv \
    /proc/meminfo /proc/vmstat /proc/stat /proc/diskstats /proc/pressure/memory /proc/pressure/cpu /proc/pressure/io 2>/dev/null
  n=$((n+1))
  if [ $((n%2)) -eq 0 ]; then   # once a second: every process with its memory and OOM score (shell builtins only, no extra processes)
    for d in /proc/[0-9]*; do
      p=${d#/proc/}
      [ "$p" = "$$" ] && continue
      read -r oom 2>/dev/null < $d/oom_score || continue
      read -r adj 2>/dev/null < $d/oom_score_adj || continue
      read -r comm 2>/dev/null < $d/comm || continue
      read -r _ rss _ 2>/dev/null < $d/statm || continue
      echo "@p $p $rss $oom $adj $comm"
    done
  fi
  echo "@end"
  sleep 0.5
done'''

HERE = os.path.dirname(os.path.abspath(__file__))
lock = threading.Lock()
S = {"target": "", "session": 0, "samples": [], "marks": {}, "outputs": {}, "status": "Select a container", "log": None, "proc": None, "rec": False, "gap": False}


def docker(*args, **kw):
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    kw.setdefault("errors", "replace")
    return subprocess.run(["docker", *args], **kw)


def containers():
    try:
        r = docker("ps", "--format", "{{.Names}}", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return r.stdout.split() if r.returncode == 0 else []


NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,200}$")


def create_container(body):
    """Create a new container. Returns (name, error). All values are validated and no shell is involved."""
    name, image = str(body.get("name", "")).strip(), str(body.get("image", "")).strip()
    if not NAME_RE.match(name):
        return None, "Name may only contain letters, digits and ._- (up to 63 characters)"
    if not IMAGE_RE.match(image):
        return None, "Invalid image name (e.g. python:3.12-slim)"
    args = ["run", "-d", "--name", name]
    try:
        mem = body.get("memory_mb")
        if mem not in (None, ""):
            mem = int(mem)
            if not 6 <= mem <= 1048576:
                return None, "Memory must be at least 6 MB"
            swap = int(body.get("swap_mb") or 0)
            if swap < 0:
                return None, "Swap must be 0 or more"
            args += ["--memory", f"{mem}m", "--memory-swap", f"{mem + swap}m"]
        cpus = body.get("cpus")
        if cpus not in (None, ""):
            cpus = float(cpus)
            if not 0.01 <= cpus <= 256:
                return None, "CPUs must be at least 0.01"
            args += ["--cpus", f"{cpus:g}"]
    except (ValueError, TypeError):
        return None, "Memory, swap and CPUs must be numbers"
    args += [image, "sleep", "infinity"]
    try:
        r = docker(*args, timeout=600)  # pulling a new image can take a while
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"Failed to run docker: {e}"
    if r.returncode:
        lines = [l for l in r.stderr.strip().splitlines() if l and not l.startswith("Run 'docker")]
        return None, (lines[-1] if lines else "Could not create the container")[:300]
    return name, None


def list_all():
    """All containers including stopped ones, with their limits (like the Docker Desktop list)."""
    try:
        ids = docker("ps", "-aq", timeout=10).stdout.split()
        if not ids:
            return []
        r = docker("inspect", *ids, timeout=15)
        data = json.loads(r.stdout) if r.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return []
    out = []
    for d in data:
        hc, st = d.get("HostConfig") or {}, d.get("State") or {}
        out.append({"name": d["Name"].lstrip("/"), "image": (d.get("Config") or {}).get("Image", ""),
                    "state": st.get("Status", ""), "created": d.get("Created", ""),
                    "mem": hc.get("Memory") or 0, "swap": hc.get("MemorySwap") or 0,
                    "cpus": (hc.get("NanoCpus") or 0) / 1e9})
    return sorted(out, key=lambda c: c["created"], reverse=True)


def clear_target():
    with lock:
        if S["log"]:
            S["log"].close()
        if S["proc"]:
            S["proc"].kill()
        S.update(target="", session=S["session"] + 1, samples=[], marks={}, outputs={}, log=None,
                 status="Select a container", rec=False, gap=False)


def container_action(name, action):
    """Start/stop/delete. Only names in the list are accepted. Returns an error string or None."""
    if not NAME_RE.match(name) or name not in [c["name"] for c in list_all()]:
        return "No such container"
    args = {"start": ["start", name], "stop": ["stop", "-t", "2", name], "delete": ["rm", "-f", name]}.get(action)
    if not args:
        return "Unknown action"
    if action == "delete":
        with lock:
            was_target = S["target"] == name
        if was_target:
            clear_target()
    try:
        r = docker(*args, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"Failed to run docker: {e}"
    if r.returncode:
        lines = [l for l in r.stderr.strip().splitlines() if l]
        return (lines[-1] if lines else "Failed")[:300]
    return None


def open_log(name):
    """Start the log file for a container. Called the first time recording is turned on, so a container that is only
    looked at does not leave an empty file behind."""
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    path = os.path.join(HERE, "logs", f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
    return open(path, "a", encoding="utf-8")


def set_rec(on):
    with lock:
        if on and not S["target"]:
            return
        if on and not S["rec"]:
            S["gap"] = True
        if on and S["log"] is None:
            S["log"] = open_log(S["target"])
        S["rec"] = on
        log_line({"event": "rec", "t": time.time(), "on": on})


LOG_RE = re.compile(r"^[^/\\\0]+\.jsonl$")


def logs_dir():
    return os.path.join(HERE, "logs")


def active_log():
    """File name of the recording that is being written right now (it must not be deleted)."""
    with lock:
        f = S["log"]
    return os.path.basename(f.name) if f else ""


def delete_logs(files):
    """Delete recordings by file name. Only *.jsonl directly inside logs/, never the one being written."""
    base, active = os.path.realpath(logs_dir()), active_log()
    deleted, skipped = [], []
    for name in files:
        name = str(name)
        path = os.path.realpath(os.path.join(base, name))
        if not LOG_RE.match(name) or os.path.dirname(path) != base:
            skipped.append({"file": name, "reason": "Not a recording"})
        elif name == active:
            skipped.append({"file": name, "reason": "Being recorded right now"})
        else:
            try:
                os.remove(path)
                deleted.append(name)
            except FileNotFoundError:
                skipped.append({"file": name, "reason": "Already gone"})
            except OSError as e:
                skipped.append({"file": name, "reason": str(e)})
    return {"deleted": deleted, "skipped": skipped}


def list_logs(limit=60):
    out = []
    try:
        names = [n for n in os.listdir(logs_dir()) if LOG_RE.match(n)]
    except OSError:
        return []
    for n in names:
        try:
            st = os.stat(os.path.join(logs_dir(), n))
        except OSError:
            continue
        out.append({"file": n, "size": st.st_size, "mtime": st.st_mtime,
                    "target": re.sub(r"-\d{8}-\d{6}\.jsonl$", "", n)})
    return sorted(out, key=lambda x: x["mtime"], reverse=True)[:limit]


def read_log(name, limit=40000):
    """Turn a past log file into the shape the page uses (samples, marks, outputs)."""
    if not LOG_RE.match(name) or name not in [l["file"] for l in list_logs()]:
        return None
    samples, marks, outputs = [], [], {}
    with open(os.path.join(logs_dir(), name), encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                o = json.loads(line)
            except ValueError:  # the last line of a file being written may be incomplete
                continue
            ev = o.get("event")
            if ev is None and "t" in o:
                samples.append(o)
            elif ev == "start":
                marks.append({"id": f"a{len(marks)}", "cmd": o.get("cmd", ""), "start": o["t"], "end": None, "rc": None})
            elif ev == "end":
                m = next((m for m in marks if m["cmd"] == o.get("cmd") and m["end"] is None), None)
                if m:
                    m["end"], m["rc"] = o["t"], o.get("exit")
            elif ev == "output":
                m = next((m for m in marks if m["cmd"] == o.get("cmd") and m["end"] is not None and m["id"] not in outputs), None)
                if m:
                    outputs[m["id"]] = o.get("output", "")
    if len(samples) > limit:  # thin out if too long: values are cumulative so rates stay correct, and gaps are carried over
        k, kept, gap = -(-len(samples) // limit), [], False
        for i, d in enumerate(samples):
            gap = gap or bool(d.get("gap"))
            if i % k == 0 or i == len(samples) - 1:
                if gap:
                    d = {**d, "gap": True}
                kept.append(d)
                gap = False
        samples = kept
    return {"target": re.sub(r"-\d{8}-\d{6}\.jsonl$", "", name), "samples": samples, "marks": marks, "outputs": outputs}


def log_line(obj):
    if S["log"]:
        S["log"].write(json.dumps(obj, ensure_ascii=False) + "\n")
        S["log"].flush()


def set_target(name):
    with lock:
        if S["log"]:
            S["log"].close()
        S.update(target=name, session=S["session"] + 1, samples=[], marks={}, outputs={},
                 status="Connecting", log=None, rec=False, gap=False)   # recording is off until the user starts it
        if S["proc"]:
            S["proc"].kill()


# What vmstat / iostat read. Inside a container these /proc files describe the whole Linux VM, not the container.
MEMINFO = {"MemTotal:": "vm_total", "MemFree:": "vm_free", "Buffers:": "vm_buff", "Cached:": "vm_cache",
           "AnonPages:": "vm_anon", "Dirty:": "vm_dirty", "Writeback:": "vm_wb",
           "SwapTotal:": "vm_swaptotal", "SwapFree:": "vm_swapfree"}
VMSTAT = ("pgscan_direct", "pgscan_kswapd", "pgsteal_direct", "pgsteal_kswapd", "pswpin", "pswpout", "pgpgin", "pgpgout", "pgfault", "pgmajfault")
WHOLE_DISK = re.compile(r"^(vd[a-z]+|sd[a-z]+|xvd[a-z]+|hd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")  # skip partitions: they double count


def parse_vm(d, name, p):
    """Fill the vm_* values of one sample from one /proc line. p is the line split on whitespace."""
    if name == "/proc/meminfo":
        if p[0] in MEMINFO:
            d[MEMINFO[p[0]]] = int(p[1]) * 1024  # kB -> bytes
    elif name == "/proc/vmstat":
        if p[0] in VMSTAT:
            d["vm_" + p[0]] = int(p[1])
    elif name == "/proc/stat":
        if p[0] == "cpu":  # the all-CPUs line: user nice system idle iowait irq softirq steal ...
            n = [int(x) for x in p[1:9]] + [0] * 8
            d.update(vm_cpu_user=n[0] + n[1], vm_cpu_sys=n[2] + n[5] + n[6], vm_cpu_idle=n[3],
                     vm_cpu_wait=n[4], vm_cpu_steal=n[7], vm_cpu_total=sum(n[:8]))
        elif p[0] in ("ctxt", "intr", "procs_running", "procs_blocked"):
            d["vm_" + {"ctxt": "ctxt", "intr": "intr", "procs_running": "run", "procs_blocked": "blocked"}[p[0]]] = int(p[1])
    elif name == "/proc/diskstats":
        if len(p) >= 14 and WHOLE_DISK.match(p[2]):
            for key, i in (("vm_rios", 3), ("vm_rsect", 5), ("vm_rms", 6), ("vm_wios", 7), ("vm_wsect", 9),
                           ("vm_wms", 10), ("vm_ticks", 12), ("vm_aqu", 13)):
                d[key] = d.get(key, 0) + int(p[i])
    elif name.startswith("/proc/pressure/") and p[0] in ("some", "full"):
        d["vm_" + {"memory": "mem", "cpu": "cpu", "io": "io"}.get(name.rsplit("/", 1)[1], "x") + "_" + p[0]] = int(p[-1].split("=")[1])


def parse(t, lines):
    d = {"t": t}
    marks = []
    procs = []
    for ln in lines:
        if ln.startswith("@p "):  # one process: pid, resident pages, oom_score, oom_score_adj, name
            f = ln[3:].split(" ", 4)
            try:
                procs.append([int(f[0]), f[4] if len(f) > 4 else "", int(f[1]), int(f[2]), int(f[3])])
            except (ValueError, IndexError):
                pass
            continue
        name, sep, rest = ln.partition(":")
        if not sep:
            continue
        if name.endswith("/marks.tsv"):
            marks.append(rest.split("\t", 4))
            continue
        p = rest.split()
        if not p:
            continue
        try:
            if name.startswith("/proc/"):
                parse_vm(d, name, p)
            elif name in ("memory.current", "memory.swap.current", "pids.current"):
                d[{"memory.current": "cur", "memory.swap.current": "swap", "pids.current": "pids"}[name]] = int(p[0])
            elif name == "memory.max":
                d["max"] = None if p[0] == "max" else int(p[0])
            elif name == "memory.stat":
                key = {"anon": "anon", "file": "file", "file_dirty": "dirty", "shmem": "shmem", "slab": "slab",
                       "pgscan": "pgscan", "pgsteal": "pgsteal", "pgscan_direct": "scan_direct",
                       "pgscan_kswapd": "scan_kswapd", "pgmajfault": "majfault",
                       "pswpin": "swpin", "pswpout": "swpout", "pgfault": "fault"}.get(p[0])
                if key:
                    d[key] = int(p[1])
            elif name == "memory.events" and p[0] in ("high", "oom_kill"):
                d[p[0]] = int(p[1])
            elif name.endswith(".pressure"):
                key = name.split(".")[0].replace("memory", "mem") + "_" + p[0]
                d[key] = int(p[-1].split("=")[1])
            elif name == "cpu.stat" and p[0] in ("usage_usec", "nr_throttled", "throttled_usec"):
                d[p[0]] = int(p[1])
            elif name == "io.stat":
                for kv in p[1:]:
                    k, _, v = kv.partition("=")
                    if k in ("rbytes", "wbytes"):
                        d[k] = d.get(k, 0) + int(v)
        except (ValueError, IndexError):
            pass
    if procs:
        procs.sort(key=lambda x: (-x[3], x[0]))
        d["procs"] = procs[:16]
    return d, marks


def add_sample(session, d, marks):
    with lock:
        if session != S["session"]:
            return
        if not S["rec"]:  # recording stopped: drop the values. Command marks stay in the container, so they catch up after resuming
            S["status"] = "Recording stopped"
            return
        for m in marks:
            if len(m) != 5:
                continue
            try:
                t = float(m[0].split(".%")[0])
            except ValueError:
                continue
            _, kind, mid, rc, cmd = m
            cur = S["marks"].get(mid)
            if kind == "S" and not cur:
                S["marks"][mid] = {"id": mid, "cmd": cmd, "start": t, "end": None, "rc": None}
                log_line({"event": "start", "t": t, "cmd": cmd})
            elif kind == "E" and cur and cur["end"] is None:
                cur["end"], cur["rc"] = t, int(rc) if rc.isdigit() else None
                log_line({"event": "end", "t": t, "cmd": cur["cmd"], "exit": cur["rc"]})
        if S["gap"]:  # first sample after stopping and resuming: break the chart line here
            d["gap"], S["gap"] = True, False
        S["samples"].append(d)
        S["status"] = "Recording"
        log_line(d)


def collect():
    while True:
        with lock:
            name, session = S["target"], S["session"]
        if not name:
            time.sleep(0.5)
            continue
        try:
            r = docker("exec", "-i", name, "sh", "-c", "cat > /usr/local/bin/run && chmod +x /usr/local/bin/run",
                       input=RUN_SH, timeout=15)
            install_err = r.stderr.strip() if r.returncode else ""
            proc = subprocess.Popen(["docker", "exec", name, "sh", "-c", LOOP],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")
            with lock:
                S["proc"] = proc
            t, buf = None, []
            for ln in proc.stdout:
                ln = ln.rstrip("\n")
                if session != S["session"]:
                    break
                if ln.startswith("@t "):
                    try:
                        t = float(ln[3:].split(".%")[0])
                    except ValueError:
                        t = time.time()
                    buf = []
                elif ln == "@end" and t is not None:
                    add_sample(session, *parse(t, buf))
                else:
                    buf.append(ln)
            proc.kill()
            proc.wait()
            with lock:
                if session == S["session"]:
                    S["status"] = "Disconnected. Retrying" + (f" ({install_err})" if install_err else "")
        except (OSError, subprocess.TimeoutExpired) as e:
            with lock:
                S["status"] = f"Failed to run docker: {e}"
        time.sleep(1.5)


def exec_run(name, cmd, mid, keep=4000):
    """Run cmd inside the container through the run tool (so it is recorded). Returns (exit code, output)."""
    try:
        r = subprocess.run(["docker", "exec", "-e", f"MEMLAB_ID={mid}", name, "/usr/local/bin/run", cmd],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        rc, out = r.returncode, r.stdout[-keep:]
    except OSError as e:
        rc, out = None, str(e)
    with lock:
        S["outputs"][mid] = out
        log_line({"event": "output", "cmd": cmd, "output": out})
    return rc, out


def run_cmd(name, cmd, mid):
    exec_run(name, cmd, mid)


ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")

# ---------------------------------------------------------------------------------------------------------
# Scenarios. Everything a scenario may run is declared in scenarios.json:
#  - container steps run inside the scenario's own container, through the run tool
#  - host steps run on this machine, but only text that is in scenarios.json (the page sends only an id and a step number)
#  - anything removed is selected by the label memlab=1 AND a name that starts with memlab-<scenario id>
# ---------------------------------------------------------------------------------------------------------
SCEN_FILE = os.path.join(HERE, "scenarios.json")
WORK = os.path.join(HERE, "work")  # scratch folder for host steps (kubeconfig, restore data)
LABEL = "memlab=1"
SC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
VM_PATH_RE = re.compile(r"^/proc/sys/vm/[a-z_]+$")
SC = {"state": {}, "procs": {}}  # per scenario id: state dict / running host processes (guarded by lock)


class ScenarioError(Exception):
    pass


def host_env(extra=None):
    env = dict(os.environ)
    env["PATH"] = ":".join([os.path.expanduser("~/.docker/bin"), "/opt/homebrew/bin", "/usr/local/bin", env.get("PATH", "")])
    env.update(extra or {})
    return env


def load_scenarios():
    data = json.loads(read_file(SCEN_FILE))
    templates = data.get("templates", {})
    out = []
    for sc in data.get("scenarios", []):
        if SC_ID_RE.match(str(sc.get("id", ""))) and sc.get("template") in templates and isinstance(sc.get("steps"), list):
            out.append(sc)
    return {"templates": templates, "scenarios": out, "ideas": data.get("ideas", [])}


def cmd_locked(sc, tpl):
    """Commands of these scenarios can only be changed in scenarios.json: they run on the Mac, in a --privileged
    container, in the cluster, or change VM-wide settings. The page may still edit their texts."""
    return (tpl.get("kind") != "docker" or bool(tpl.get("privileged")) or "--privileged" in sc.get("extra_args", [])
            or bool(sc.get("vm_settings")) or bool(sc.get("vm_wide")))


SCEN_LOCK = threading.Lock()
TEXT_LIMITS = {"title": 200, "summary": 1500, "reproduces": 1500, "problem": 1500, "category": 40, "watch": 3000, "expect": 3000, "explain": 6000}


def save_scenario(sid, body):
    """Save an edit from the page into scenarios.json. Returns (payload, http status).
    The page may change texts and the commands that run inside an ordinary container. It can never add or change
    a command that runs on the Mac, and it can never change a template, a --privileged setting or a VM-wide setting."""
    fields, steps_in = body.get("fields"), body.get("steps")
    if not isinstance(fields, dict) or not isinstance(steps_in, list):
        return {"error": "fields and steps are required"}, 400
    clean = {}
    for k, limit in TEXT_LIMITS.items():
        v = fields.get(k, "")
        if not isinstance(v, str):
            return {"error": f"{k} must be text"}, 400
        v = v.strip()
        if len(v) > limit:
            return {"error": f"{k} is longer than {limit} characters"}, 400
        if k in ("title", "category") and not v:
            return {"error": f"{k} cannot be empty"}, 400
        clean[k] = v
    focus = body.get("focus")
    if focus is not None and (not isinstance(focus, list) or len(focus) > 20 or not all(isinstance(x, str) and 0 < len(x) <= 80 for x in focus)):
        return {"error": "focus must be a list of graph titles"}, 400
    if not 1 <= len(steps_in) <= 30:
        return {"error": "A scenario needs 1 to 30 steps"}, 400
    with SCEN_LOCK:
        data = json.loads(read_file(SCEN_FILE))
        sc = next((x for x in data.get("scenarios", []) if x.get("id") == sid), None)
        tpl = data.get("templates", {}).get(sc.get("template")) if sc else None
        if not sc or tpl is None:
            return {"error": "No such scenario"}, 404
        st = scenario_states().get(sid, {"state": "idle", "steps": {}})
        if st["state"] in ("creating", "preparing", "cleaning") or any(r.get("state") == "running" for r in st["steps"].values()):
            return {"error": "Wait until the environment and its steps are idle, then save"}, 409
        locked, old, new, used = cmd_locked(sc, tpl), sc["steps"], [], set()
        for item in steps_in:
            if not isinstance(item, dict) or not isinstance(item.get("desc"), str) or not isinstance(item.get("cmd", ""), str):
                return {"error": "Bad step"}, 400
            desc, cmd, i = item["desc"].strip(), item.get("cmd", "").strip(), item.get("i")
            if not desc or len(desc) > 300:
                return {"error": "Each step needs a description of up to 300 characters"}, 400
            if i is None:  # a new step: always runs inside the container
                if locked:
                    return {"error": "Steps cannot be added to this scenario here (its commands run outside a plain container). Edit scenarios.json."}, 403
                if not cmd or len(cmd) > 4000:
                    return {"error": "Each command needs 1 to 4000 characters"}, 400
                new.append({"desc": desc, "cmd": cmd})
                continue
            if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(old) or i in used:
                return {"error": "Bad step number"}, 400
            used.add(i)
            step = dict(old[i])
            step["desc"] = desc
            if step.get("where", "container") != "host" and not locked:
                if not cmd or len(cmd) > 4000:
                    return {"error": "Each command needs 1 to 4000 characters"}, 400
                step["cmd"] = cmd
            new.append(step)
        host_missing = [i for i, x in enumerate(old) if x.get("where") == "host" and i not in used]
        if host_missing or (locked and sorted(used) != list(range(len(old)))):
            return {"error": "Steps that run on your Mac, or in a locked scenario, cannot be removed here. Edit scenarios.json."}, 403
        for k in ("reproduces", "problem"):  # optional: do not add an empty one to a scenario that has none
            if not clean[k] and k not in sc:
                del clean[k]
        sc.update(clean)
        if focus is not None:
            sc["focus"] = focus
        sc["steps"] = new
        text = json.dumps(data, indent=1, ensure_ascii=False)
        json.loads(text)
        try:
            if os.path.exists(SCEN_FILE):
                shutil.copyfile(SCEN_FILE, SCEN_FILE + ".bak")
            tmp = SCEN_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, SCEN_FILE)
        except OSError as e:
            return {"error": f"Could not write scenarios.json: {e}"}, 500
    with lock:  # step numbers may have moved, so earlier results no longer belong to the same steps
        if sid in SC["state"]:
            SC["state"][sid]["steps"] = {}
    return {}, 200


def find_scenario(sid):
    data = load_scenarios()
    sc = next((x for x in data["scenarios"] if x["id"] == sid), None)
    return (sc, data["templates"][sc["template"]]) if sc else (None, None)


def scenario_warnings(sc, tpl):
    w = []
    if tpl.get("privileged") or "--privileged" in sc.get("extra_args", []):
        w.append("Runs a --privileged container. It can change devices and kernel settings of the whole Docker Desktop VM, not only this container.")
    if tpl.get("kind") == "kind":
        w.append("Installs kind and kubectl with Homebrew if they are missing, and creates a local Kubernetes cluster named memlab (several GB of images).")
    if sc.get("vm_wide"):
        w.append("A step changes something that applies to the whole Docker Desktop VM, so it affects every container.")
    if sc.get("vm_settings"):
        w.append("Changes VM-wide kernel settings. The original values are saved and put back on Cleanup.")
    return w + [str(x) for x in sc.get("warn", [])]


def docker_error(r):
    lines = [l for l in (r.stderr or r.stdout or "").strip().splitlines() if l.strip() and not l.startswith("Run 'docker")]
    return (lines[-1] if lines else "docker failed")[:300]


def sc_state(sid):
    return SC["state"].setdefault(sid, {"state": "idle", "log": "", "error": "", "container": "", "steps": {}})


def sc_log(sid, text):
    with lock:
        st = sc_state(sid)
        st["log"] = (st["log"] + text.rstrip("\n") + "\n")[-20000:]


def sc_run_host(sid, cmd, timeout, env=None, label=""):
    """Run a host command from scenarios.json (or a fixed command of this file), log its output."""
    if label:
        sc_log(sid, f"$ {label}")
    try:
        r = subprocess.run(cmd, shell=isinstance(cmd, str), cwd=WORK, env=host_env(env), capture_output=True, text=True,
                           errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ScenarioError(f"Timed out: {label or cmd}")
    except OSError as e:
        raise ScenarioError(str(e))
    out = (r.stdout + r.stderr).strip()
    if out:
        sc_log(sid, out[-3000:])
    return r.returncode, out


def sc_inspect(name):
    r = docker("inspect", "--format", "{{json .}}", name, timeout=15)
    if r.returncode:
        return None
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


def vm_set(sid, path, value):
    """Write a /proc/sys/vm value through a short-lived privileged helper (the setting is VM-wide)."""
    if not VM_PATH_RE.match(path) or not re.match(r"^[0-9A-Za-z_.\- ]{1,40}$", str(value)):
        raise ScenarioError(f"Not an allowed VM setting: {path}={value}")
    r = docker("run", "--rm", "--privileged", "--label", LABEL, "--name", f"memlab-{sid}--vm", "python:3.12-slim",
               "sh", "-c", f"echo '{value}' > {path}", timeout=120)
    if r.returncode:
        raise ScenarioError((r.stderr.strip().splitlines() or ["Could not change the VM setting"])[-1])


def vm_read_in_vm(path):
    """Read a /proc/sys/vm value as the Docker Desktop VM sees it (this Mac has no such file)."""
    r = docker("run", "--rm", "--label", LABEL, "--name", f"memlab-vmread-{os.getpid()}", "python:3.12-slim", "cat", path, timeout=120)
    return r.stdout.strip() if r.returncode == 0 else None


def restore_file(sid):
    return os.path.join(WORK, f"restore-{sid}.json")


def check_mac_disk(sc):
    """Docker Desktop's disk is a sparse file on this Mac. If the Mac runs out of space, the Docker VM's disk
    starts failing and Linux remounts it read-only. Refuse to start when there is not enough room."""
    need = max(3, float(sc.get("disk_gb", 0)))
    free = shutil.disk_usage(os.path.expanduser("~")).free / 1e9
    if free < need:
        raise ScenarioError(f"Your Mac has only {free:.1f} GB free and this scenario needs at least {need:.0f} GB. "
                            "Docker's disk is a sparse file on it: when the Mac runs out of space, Docker's disk turns read-only. Free some space first.")


PREP_LOCK = ('if command -v flock >/dev/null 2>&1; then exec flock /tmp/.vizlab-prep.lock sh -c "$1"; '
             'else exec sh -c "$1"; fi')


def scenario_start(sc, tpl):
    sid, name, kind = sc["id"], f"memlab-{sc['id']}", tpl.get("kind", "docker")
    try:
        check_mac_disk(sc)
        os.makedirs(WORK, exist_ok=True)
        with lock:
            st = sc_state(sid)
            st.update(state="creating", error="", log="", container=name if kind == "docker" else "")
        if kind == "docker":
            info = sc_inspect(name)
            if info and (info.get("Config", {}).get("Labels") or {}).get("memlab") != "1":
                raise ScenarioError(f"A container named {name} exists but was not created by Viz Lab. I will not touch it.")
            if info:
                if not info["State"]["Running"]:
                    docker("start", name, timeout=60)
                sc_log(sid, f"Reusing the existing container {name}.")
            else:
                args = ["run", "-d", "--name", name, "--label", LABEL, "--label", f"memlab.scenario={sid}",
                        *tpl.get("args", []), *sc.get("extra_args", []), tpl["image"], "sleep", "infinity"]
                sc_log(sid, "$ docker " + " ".join(args) + "   (pulls the image first if needed)")
                r = docker(*args, timeout=1800)
                if r.returncode:
                    raise ScenarioError(docker_error(r))
            prepared = docker("exec", name, "test", "-f", "/tmp/.vizlab-prepared", timeout=20).returncode == 0
            if not prepared:
                with lock:
                    sc_state(sid)["state"] = "preparing"
                for cmd in tpl.get("prep", []):
                    sc_log(sid, f"$ {cmd}")
                    # one setup at a time per container: if Start runs twice (a second click, or the server restarted while
                    # apt was still running), the second one waits for the first instead of failing on the apt lock
                    r = docker("exec", "-e", "DEBIAN_FRONTEND=noninteractive", name, "sh", "-c", PREP_LOCK, "sh", cmd, timeout=1800)
                    sc_log(sid, (r.stdout + r.stderr).strip()[-1500:])
                    if r.returncode:
                        raise ScenarioError(f"Setup command failed (exit {r.returncode}): {cmd}")
                docker("exec", name, "touch", "/tmp/.vizlab-prepared", timeout=20)
            apply_vm_settings(sc, sid)
            set_target(name)  # connect the graphs to this container
            set_rec(True)     # and record it, so the graphs show what the steps do
        elif kind == "kind":
            kind_start(sid)
        with lock:
            sc_state(sid)["state"] = "ready"
    except ScenarioError as e:
        with lock:
            st = sc_state(sid)
            st.update(state="error", error=str(e))
        sc_log(sid, f"ERROR: {e}")
    except Exception as e:  # never leave the page waiting forever
        with lock:
            sc_state(sid).update(state="error", error=f"{type(e).__name__}: {e}")


def apply_vm_settings(sc, sid):
    sets = sc.get("vm_settings") or []
    if not sets:
        return
    saved = {}
    if os.path.exists(restore_file(sid)):
        saved = json.load(open(restore_file(sid)))  # keep the very first originals if we start twice
    for item in sets:
        if not (isinstance(item, dict) and VM_PATH_RE.match(str(item.get("path", ""))) and "value" in item):
            raise ScenarioError('vm_settings must be a list of {"path": "/proc/sys/vm/...", "value": "..."}')
        path = item["path"]
        if path not in saved:
            orig = vm_read_in_vm(path)
            if orig is None:
                raise ScenarioError(f"Could not read {path} in the VM")
            saved[path] = orig
            json.dump(saved, open(restore_file(sid), "w"))
        sc_log(sid, f"VM setting {path}: {saved[path]} -> {item['value']}  (original saved)")
        vm_set(sid, path, item["value"])


def restore_vm_settings(sid):
    f = restore_file(sid)
    if not os.path.exists(f):
        return
    for path, orig in json.load(open(f)).items():
        sc_log(sid, f"VM setting {path}: restoring {orig}")
        vm_set(sid, path, orig)
    os.remove(f)


def kind_start(sid):
    kc = os.path.join(WORK, "kubeconfig")
    env = {"KUBECONFIG": kc}
    if not (shutil.which("kind", path=host_env()["PATH"]) and shutil.which("kubectl", path=host_env()["PATH"])):
        if not shutil.which("brew", path=host_env()["PATH"]):
            raise ScenarioError("kind and kubectl are missing and Homebrew was not found. Install them, then try again.")
        sc_log(sid, "Installing kind and kubectl with Homebrew (first time only)")
        sc_run_host(sid, "brew install kind kubectl", 1800, label="brew install kind kubectl")
    _, have = sc_run_host(sid, "kind get clusters", 60, env)
    if "memlab" in have.split():
        sc_run_host(sid, f"kind export kubeconfig --name memlab --kubeconfig '{kc}'", 60, env, label="kind export kubeconfig --name memlab")
    else:
        with lock:
            sc_state(sid)["state"] = "preparing"
        create = f"kind create cluster --name memlab --kubeconfig '{kc}'"
        rc, _ = sc_run_host(sid, create, 1800, env, label="kind create cluster --name memlab")
        if rc:  # often a leftover from a cluster that was deleted a moment ago: remove it and try once more
            sc_log(sid, "Creating the cluster failed. Removing leftovers of the memlab cluster and trying once more.")
            sc_run_host(sid, "kind delete cluster --name memlab", 300, env, label="kind delete cluster --name memlab")
            time.sleep(5)
            rc, _ = sc_run_host(sid, create, 1800, env, label="kind create cluster --name memlab")
            if rc:
                raise ScenarioError("kind create cluster failed")
    rc, _ = sc_run_host(sid, "kubectl wait --for=condition=Ready node --all --timeout=180s && "
                             "for i in $(seq 1 60); do kubectl get serviceaccount default >/dev/null 2>&1 && exit 0; sleep 1; done; exit 1",
                        300, env, label="wait until the cluster accepts pods")
    if rc:
        raise ScenarioError("The cluster did not become ready")
    if sc_inspect("memlab-control-plane"):
        set_target("memlab-control-plane")
        set_rec(True)


def scenario_step(sc, tpl, idx):
    sid, name = sc["id"], f"memlab-{sc['id']}"
    step = sc["steps"][idx]
    cmd = str(step["cmd"]).replace("{name}", name)
    where = step.get("where", "container")
    t0 = time.time()
    with lock:
        sc_state(sid)["steps"][str(idx)] = {"state": "running", "rc": None, "out": "", "t0": t0, "t1": None, "mid": ""}
    def done(rc, out, mid=""):
        with lock:
            sc_state(sid)["steps"][str(idx)].update(state="done", rc=rc, out=out, t1=time.time(), mid=mid)
    try:
        if where == "host":
            env = {"KUBECONFIG": os.path.join(WORK, "kubeconfig")} if tpl.get("kind") == "kind" else {}
            os.makedirs(WORK, exist_ok=True)
            proc = subprocess.Popen(cmd, shell=True, cwd=WORK, env=host_env(env), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
            with lock:
                SC["procs"][(sid, idx)] = proc
            try:
                out, _ = proc.communicate(timeout=1800)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, 15)
                out, _ = proc.communicate()
            done(proc.returncode, (out or "")[-12000:])
        else:
            with lock:
                running = S["target"] == name
            if not running and sc_inspect(name):
                set_target(name)
                set_rec(True)
            mid = f"w{time.time_ns()}"
            with lock:
                sc_state(sid)["steps"][str(idx)]["mid"] = mid
            rc, out = exec_run(name, cmd, mid, keep=12000)
            done(rc, out, mid)
    except Exception as e:
        done(None, f"{type(e).__name__}: {e}")
    finally:
        with lock:
            SC["procs"].pop((sid, idx), None)


def scenario_cleanup(sc, tpl):
    sid, name = sc["id"], f"memlab-{sc['id']}"
    try:
        with lock:
            sc_state(sid).update(state="cleaning", error="")
        # 1) the scenario's own undo commands (best effort)
        for item in sc.get("cleanup", []):
            cmd = str(item["cmd"]).replace("{name}", name)
            sc_log(sid, f"$ {cmd}")
            if item.get("where", "container") == "host":
                env = {"KUBECONFIG": os.path.join(WORK, "kubeconfig")} if tpl.get("kind") == "kind" else {}
                sc_run_host(sid, cmd, 300, env)
            elif sc_inspect(name):
                r = docker("exec", name, "sh", "-c", cmd, timeout=300)
                sc_log(sid, (r.stdout + r.stderr).strip()[-1500:])
        # 2) VM-wide settings back to their original values
        restore_vm_settings(sid)
        # 3) remove only things that carry the label memlab=1 and belong to this scenario
        failed = []
        for kind, rm in (("container", ["rm", "-f"]), ("network", ["network", "rm"]), ("volume", ["volume", "rm", "-f"])):
            for obj in memlab_objects(kind, sid):
                sc_log(sid, f"removing {kind} {obj}")
                r = docker(*rm, obj, timeout=120)
                if r.returncode:
                    why = docker_error(r)
                    sc_log(sid, f"  could not remove {obj}: {why}")
                    failed.append(f"{obj}: {why}")
        if tpl.get("kind") == "kind":
            sc_log(sid, "$ kind delete cluster --name memlab")
            sc_run_host(sid, "kind delete cluster --name memlab", 300, label="")
        with lock:
            was_target = S["target"] == name
        if was_target and not failed:
            clear_target()
        if failed:
            raise ScenarioError("Cleanup is not finished. " + "; ".join(failed))
        with lock:
            SC["state"][sid] = {"state": "idle", "log": "", "error": "", "container": "", "steps": {}}
    except ScenarioError as e:
        with lock:
            sc_state(sid).update(state="error", error=str(e))
    except Exception as e:
        with lock:
            sc_state(sid).update(state="error", error=f"{type(e).__name__}: {e}")


def memlab_objects(kind, sid):
    """Containers / networks / volumes with the label memlab=1 whose name is memlab-<id> or memlab-<id>--something."""
    base = f"memlab-{sid}"
    cmd = {"container": ["ps", "-a", "--format", "{{.Names}}"], "network": ["network", "ls", "--format", "{{.Name}}"],
           "volume": ["volume", "ls", "--format", "{{.Name}}"]}[kind]
    r = docker(*cmd[:-2], "--filter", f"label={LABEL}", *cmd[-2:], timeout=30)
    return [n for n in r.stdout.split() if n == base or n.startswith(base + "--")]


def scenario_states():
    """State of every scenario, including environments left over from an earlier run of this server."""
    out = {}
    existing = {}  # container name -> is it running
    try:
        r = docker("ps", "-a", "--filter", f"label={LABEL}", "--format", "{{.Names}}\t{{.State}}", timeout=15)
        if r.returncode == 0:
            for ln in r.stdout.splitlines():
                n, _, state = ln.partition("\t")
                existing[n] = state == "running"
        listed = r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        listed = False
    with lock:
        for sid, st in SC["state"].items():
            out[sid] = json.loads(json.dumps(st))
            name = st.get("container")
            if listed and name and st.get("state") == "ready":
                if name not in existing:  # removed from outside, for example in the Containers list
                    out[sid]["state"] = "idle"
                elif not existing[name]:  # it was stopped or killed (for example when the Docker VM ran out of memory)
                    out[sid]["state"] = "stopped"
        for name, running in existing.items():
            sid = name[len("memlab-"):] if name.startswith("memlab-") else ""
            if sid and "--" not in sid and sid not in out:
                out[sid] = {"state": "ready" if running else "stopped", "error": "", "container": name, "steps": {},
                            "log": "Found an environment from an earlier run." + ("" if running else " It is not running.")}
    return out


def scenario_action(action, body):
    """Handle the POST endpoints of the scenarios tab. Returns (payload, http status)."""
    sid = str(body.get("id", ""))
    sc, tpl = find_scenario(sid) if SC_ID_RE.match(sid) else (None, None)
    if not sc:
        return {"error": "No such scenario"}, 404
    if action == "save":
        return save_scenario(sid, body)
    st = scenario_states().get(sid, {"state": "idle", "steps": {}})
    if action == "start":
        warns = scenario_warnings(sc, tpl)
        if warns and not body.get("confirm"):
            return {"error": "Confirmation required", "warnings": warns}, 409
        if st["state"] in ("creating", "preparing", "cleaning"):
            return {"error": "Already busy"}, 409
        threading.Thread(target=scenario_start, args=(sc, tpl), daemon=True).start()
    elif action == "cleanup":
        if st["state"] in ("creating", "preparing", "cleaning"):
            return {"error": "Already busy"}, 409
        threading.Thread(target=scenario_cleanup, args=(sc, tpl), daemon=True).start()
    elif action in ("step", "stop"):
        try:
            idx = int(body.get("step"))
            assert 0 <= idx < len(sc["steps"])
        except (TypeError, ValueError, AssertionError):
            return {"error": "No such step"}, 400
        cur = st["steps"].get(str(idx), {})
        if action == "step":
            if st["state"] != "ready":
                return {"error": "Start the environment first"}, 409
            if cur.get("state") == "running":
                return {"error": "That step is already running"}, 409
            threading.Thread(target=scenario_step, args=(sc, tpl, idx), daemon=True).start()
        else:
            if cur.get("state") != "running":
                return {}, 200
            if sc["steps"][idx].get("where", "container") == "host":
                with lock:
                    proc = SC["procs"].get((sid, idx))
                if proc:
                    try:
                        os.killpg(proc.pid, 9 if body.get("force") else 15)
                    except OSError:
                        pass
            elif cur.get("mid"):
                err = stop_in(f"memlab-{sid}", cur["mid"], bool(body.get("force")))
                if err:
                    return {"error": err}, 400
    return {}, 200



def stop_cmd(mid, force):
    """Stop a running command of the current container. TERM first, KILL when force. Error string or None."""
    with lock:
        name, m = S["target"], S["marks"].get(mid)
    if not name or not ID_RE.match(mid) or not m:
        return "No such command"
    if m["end"] is not None:
        return None  # already finished
    return stop_in(name, mid, force)


def stop_in(name, mid, force):
    try:
        r = docker("exec", name, "sh", "-c", STOP_SH, "stop", mid, "KILL" if force else "TERM", timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"Failed to run docker: {e}"
    if r.returncode in (0, 3, 4):  # 3/4: it ended just now, nothing left to stop
        return None
    return ([l for l in r.stderr.strip().splitlines() if l] or ["Could not stop the command"])[-1][:300]


def export_csv():
    cols = ["cur", "max", "swap", "anon", "file", "dirty", "shmem", "pgscan", "pgsteal", "scan_direct", "scan_kswapd",
            "fault", "majfault", "swpin", "swpout", "oom_kill", "mem_some", "mem_full", "cpu_some", "cpu_full", "io_some", "io_full", "usage_usec", "throttled_usec",
            "rbytes", "wbytes"]
    out = io.StringIO()
    w = csv.writer(out)
    with lock:
        vmcols = sorted({k for s in S["samples"] for k in s if k.startswith("vm_")})
    cols += vmcols  # whole-VM values (what vmstat / iostat show)
    w.writerow(["time", *cols, "command"])
    with lock:
        marks = sorted(S["marks"].values(), key=lambda m: m["start"])
        prev = 0
        for s in S["samples"]:
            # commands that were running since the previous sample (even short ones keep a row)
            cmds = [m["cmd"] for m in marks if m["start"] <= s["t"] and (m["end"] is None or m["end"] > prev)]
            w.writerow([time.strftime("%H:%M:%S", time.localtime(s["t"])), *[s.get(c, "") for c in cols], " | ".join(cmds)])
            prev = s["t"]
    return out.getvalue()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype="application/json", code=200, extra=None):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"localhost:{port}", f"127.0.0.1:{port}")

    def do_GET(self):
        if not self.local():
            return self.send({}, code=403)
        path, _, q = self.path.partition("?")
        if path == "/":
            return self.send(read_file(os.path.join(HERE, "index.html"), "rb"), "text/html")
        if path == "/api/containers":
            return self.send(containers())
        if path == "/api/scenarios":
            try:
                data = load_scenarios()
            except (OSError, ValueError) as e:
                return self.send({"error": f"Cannot read scenarios.json: {e}"}, code=500)
            for sc in data["scenarios"]:
                sc["warnings"] = scenario_warnings(sc, data["templates"][sc["template"]])
                sc["cmd_locked"] = cmd_locked(sc, data["templates"][sc["template"]])
            return self.send(data)
        if path == "/api/scenario/state":
            return self.send(scenario_states())
        if path == "/api/logs":
            if "all=1" in q:  # the Recordings page: everything, and which one is still being written
                active = active_log()
                return self.send([dict(l, active=l["file"] == active) for l in list_logs(100000)])
            return self.send(list_logs())
        if path == "/api/log":
            args = dict(kv.split("=", 1) for kv in q.split("&") if "=" in kv)
            data = read_log(urllib.parse.unquote(args.get("file", "")))
            return self.send(data if data is not None else {"error": "No such recording"}, code=200 if data is not None else 404)
        if path == "/api/all":
            return self.send(list_all())
        if path == "/api/data":
            args = dict(kv.split("=", 1) for kv in q.split("&") if "=" in kv)
            with lock:
                since = int(args.get("since", 0)) if args.get("session") == str(S["session"]) else 0
                return self.send({"session": S["session"], "target": S["target"], "status": S["status"],
                                  "samples": S["samples"][since:], "marks": list(S["marks"].values()),
                                  "outputs": S["outputs"], "rec": S["rec"]})
        if path == "/export.csv":
            return self.send("\ufeff" + export_csv(), "text/csv",
                             extra={"Content-Disposition": "attachment; filename=vizlab.csv"})
        self.send({}, code=404)

    def do_POST(self):
        # check the header this page adds, so other websites can't secretly send commands
        if not self.local() or self.headers.get("X-Memlab") != "1":
            return self.send({}, code=403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except ValueError:
            return self.send({}, code=400)
        if self.path == "/api/target":
            name = str(body.get("name", ""))
            if name not in containers():
                return self.send({"error": "Not a running container"}, code=400)
            set_target(name)
            return self.send({})
        if self.path.startswith("/api/scenario/"):
            payload, code = scenario_action(self.path.rsplit("/", 1)[1], body)
            return self.send(payload, code=code)
        if self.path == "/api/logs/delete":
            files = body.get("files")
            if not isinstance(files, list) or not files or len(files) > 5000:
                return self.send({"error": "files must be a list"}, code=400)
            return self.send(delete_logs(files))
        if self.path == "/api/rec":
            set_rec(bool(body.get("on")))
            return self.send({})
        if self.path == "/api/container":
            err = container_action(str(body.get("name", "")), str(body.get("action", "")))
            return self.send({"error": err} if err else {}, code=400 if err else 200)
        if self.path == "/api/create":
            name, err = create_container(body)
            if err:
                return self.send({"error": err}, code=400)
            set_target(name)
            return self.send({"name": name})
        if self.path == "/api/stop":
            err = stop_cmd(str(body.get("id", "")), bool(body.get("force")))
            return self.send({"error": err} if err else {}, code=400 if err else 200)
        if self.path == "/api/run":
            cmd = str(body.get("cmd", "")).strip()
            with lock:
                name = S["target"]
            if not name or not cmd:
                return self.send({"error": "A container and a command are required"}, code=400)
            threading.Thread(target=run_cmd, args=(name, cmd, f"w{time.time_ns()}"), daemon=True).start()
            return self.send({})
        self.send({}, code=404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--container", default="")
    ap.add_argument("-p", "--port", type=int, default=8080)
    ap.add_argument("--scenarios", default="", help="path of a scenarios file (default: scenarios.json next to this script)")
    a = ap.parse_args()
    if a.scenarios:
        global SCEN_FILE
        SCEN_FILE = os.path.abspath(a.scenarios)
    names = containers()
    name = a.container or ("reclaim" if "reclaim" in names else (names[0] if len(names) == 1 else ""))
    if name:
        set_target(name)
    threading.Thread(target=collect, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"Viz Lab: http://localhost:{a.port}  (Ctrl+C to quit)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if S["proc"]:
            S["proc"].kill()


if __name__ == "__main__":
    main()
