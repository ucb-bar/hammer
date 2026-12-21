"""sledgehammer: the branded launcher + CLI for the SledgeHammer Airflow stack.

Running ``sledgehammer`` with no arguments brings the stack up through the
standalone launcher. A checkout's first ``scripts/uv_setup.sh`` makes the lite
stack its default; checkouts set up before that start the full stack. The UI
has one login, you, with the password in .sledgehammer/airflow-ui-password.json.
Any other arguments pass straight through to the Airflow CLI, with the database
secrets and AIRFLOW_HOME loaded first, so commands like ``sledgehammer db
migrate`` work without exporting anything by hand.

  sledgehammer                 launch this checkout's default stack
  sledgehammer standalone      same as above
  sledgehammer lite            scheduler, dag-processor and api-server, sized for a small VM
  sledgehammer full            adds the triggerer, live logs of running tasks and pgAdmin
  sledgehammer db migrate      run an airflow command with secrets loaded
  sledgehammer dags list       (any airflow subcommand works)

Flow commands -- hammer's flags, the DAG as plumbing, no GUI required:

  sledgehammer run syn par --obj_dir build/Top
      Trigger the selected stages on an already-registered DAG and stream
      task states until the run finishes. Exit code follows the run, so it
      drops into a Makefile exactly where hammer-vlsi did. Generate the DAG
      first: cd <vlsi dir> && sledgehammer buildfile.
  cd vlsi && sledgehammer buildfile [VAR=val ...] [--target NAME]
      Generate and register the DAG: runs `make buildfile` (`make build`
      where that is the only rule) with this venv's python first on PATH,
      so no venv needs activating. Extra arguments go to make.
  sledgehammer run drc lvs --obj_dir build/Top
  sledgehammer run syn --obj_dir build/Top --no-wait
      Trigger and return immediately (prints the run id).
  cd vlsi && sledgehammer par-RocketTile
      The Makefile target names work verbatim: <stage>, <stage>-<module>,
      and redo-<stage>[-<module>]. Run from the vlsi directory and the
      DAG generated there is found with no flags; make never runs.
  sledgehammer par --force
      Rerun par even if nothing changed (redo-par is the same); stages before
      it still rerun only if they changed. --forceall reruns every stage the
      run executes.

  sledgehammer status --design Top          latest run, per-task table
  sledgehammer runs --design Top            recent runs
  sledgehammer cancel                       stop the run holding this build: mark it failed,
                                            stop its processes here and free its build folder
  sledgehammer cancel <run_id> --yes        stop that run, without asking first

Which Postgres Airflow and the cache use:

  sledgehammer postgres show        where each points, and whether it answers
  sledgehammer postgres use local   switch both to your own local Postgres
  sledgehammer postgres configure   switch both to any other Postgres
  sledgehammer postgres cache       move only the cache to another Postgres

Set SLEDGE_DRYRUN=1 to print what it would run instead of running it.
"""
import json
import math
import os
import stat
import subprocess
import sys
import time
from typing import NoReturn

# hammer/shell/sledgehammer_cli.py -> repo root is three levels up.
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LAUNCHER = os.path.join(REPO, "scripts", "airflow-standalone-ldap.py")
# First-arg values that mean "bring the server up" rather than an airflow passthrough.
LAUNCH_WORDS = {"", "standalone", "up", "start", "serve", "lite", "full"}
HELP_WORDS = {"-h", "--help", "help"}


def _venv_bin(name: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(sys.executable)), name)


DELEGATED_ENV = "SLEDGE_DELEGATED"


def _owned_by_me(path: str) -> bool:
    """Owned by the invoking user and not writable by others, so nobody else can plant code there."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    return st.st_uid == os.getuid() and not st.st_mode & stat.S_IWOTH


def _is_checkout(path: str) -> bool:
    """A SledgeHammer checkout of ours with the full stack set up: the launcher, plus sledgehammer and airflow in its .venv."""
    bindir = os.path.join(path, ".venv", "bin")
    exe = os.path.join(bindir, "sledgehammer")
    return (os.path.isfile(os.path.join(path, "scripts", "airflow-standalone-ldap.py"))
            and all(os.path.isfile(p) and os.access(p, os.X_OK) for p in (exe, os.path.join(bindir, "airflow")))
            and all(_owned_by_me(p) for p in (path, bindir, exe)))


def _checkout_for_cwd() -> str:
    """The checkout the cwd is in (itself, a workspace's hammer/, or Chipyard's vlsi/hammer), else REPO.

    The hammer/ and vlsi/hammer/ children only count below $HOME (or below / outside it),
    so a checkout sitting directly in ~ does not capture every directory under it.
    """
    try:
        level = os.path.realpath(os.getcwd())
    except OSError:
        return REPO
    home = os.path.realpath(os.path.expanduser("~"))
    floor = home if (level + os.sep).startswith(home + os.sep) else os.sep
    while True:
        cands = [level]
        if level != floor and (level + os.sep).startswith(floor.rstrip(os.sep) + os.sep):
            cands += [os.path.join(level, "hammer"), os.path.join(level, "vlsi", "hammer")]
        for cand in cands:
            if _is_checkout(cand):
                return cand
        parent = os.path.dirname(level)
        if parent == level:
            return REPO
        level = parent


def _delegate_to_checkout_venv() -> None:
    """Re-exec into the chosen checkout's venv when this copy runs on another python (a conda env, another checkout)."""
    if os.environ.pop(DELEGATED_ENV, None):
        return
    venv = os.path.join(_checkout_for_cwd(), ".venv")
    exe = os.path.join(venv, "bin", "sledgehammer")
    if not (os.path.isfile(exe) and os.access(exe, os.X_OK)):
        return
    if os.path.realpath(sys.prefix) == os.path.realpath(venv):
        return
    os.environ[DELEGATED_ENV] = "1"
    try:
        os.execv(exe, [exe] + sys.argv[1:])
    except OSError as e:
        os.environ.pop(DELEGATED_ENV, None)
        print(f"[sledgehammer] could not hand off to {exe} ({e}); running this copy instead.", file=sys.stderr)


def _no_airflow_exit() -> NoReturn:
    sys.exit(f"[sledgehammer] there is no airflow next to this copy's python ({sys.executable}),\n"
             f"  which belongs to {REPO}. Another sledgehammer on PATH may be shadowing the one\n"
             f"  setup installed; check with: type -a sledgehammer")


def _note_foreign_airflow_home() -> None:
    """Say so when an exported AIRFLOW_HOME is a different checkout, whose DAGs this run would use."""
    home = os.environ.get("AIRFLOW_HOME")
    if home and os.path.isfile(os.path.join(home, "scripts", "airflow-standalone-ldap.py")) \
            and os.path.realpath(home) != os.path.realpath(REPO):
        print(f"[sledgehammer] note: AIRFLOW_HOME is {home}, a different checkout than this one ({REPO}),\n"
              f"  so its airflow.cfg and DAG folder are used. To use this checkout's, unset AIRFLOW_HOME\n"
              f"  where it is set (your shell or your stack env file).",
              file=sys.stderr)


def _load_secrets() -> None:
    """Decrypt the same GPG secrets the launcher uses into the environment, so
    airflow passthrough commands can reach the metadata DB. No-op if there's no
    secrets file, apart from one stderr line whenever no metadata DB connection
    ends up set, naming the airflow.cfg that Airflow then falls back to.
    """
    enc = os.path.expanduser(os.environ.get(
        "SLEDGE_SECRETS_FILE", os.path.join(REPO, ".sledgehammer", "airflow-secrets.env.gpg")))
    # reuse-already-loaded secrets: skip a redundant decrypt (and passphrase
    # prompt) when they're already exported into this environment.
    if os.environ.get("AIRFLOW__DATABASE__SQL_ALCHEMY_CONN"):
        return
    cfg = os.environ.get("AIRFLOW_CONFIG") or os.path.join(
        os.environ.get("AIRFLOW_HOME", REPO), "airflow.cfg")
    if not os.path.exists(enc):
        print(f"[sledgehammer] no secrets file at {enc} and AIRFLOW__DATABASE__SQL_ALCHEMY_CONN "
              f"is unset, so Airflow falls back to sql_alchemy_conn in {cfg}.", file=sys.stderr)
        return
    try:
        if sys.stdin.isatty():
            os.environ.setdefault("GPG_TTY", os.ttyname(sys.stdin.fileno()))
    except Exception:
        pass
    attempts = 3
    res = None
    for attempt in range(1, attempts + 1):
        res = subprocess.run(
            ["gpg", "--quiet", "--no-symkey-cache", "--decrypt", enc],
            capture_output=True)
        if res.returncode == 0:
            break
        if attempt < attempts:
            print(f"[sledgehammer] that passphrase didn't work "
                  f"(attempt {attempt}/{attempts}) -- try again, or Ctrl-C to quit.")
        else:
            sys.stderr.write(res.stderr.decode("utf-8", "ignore"))
            sys.exit(f"[sledgehammer] could not decrypt secrets after {attempts} tries.")
    for raw in res.stdout.decode("utf-8", "ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        os.environ[key] = val
    if not os.environ.get("AIRFLOW__DATABASE__SQL_ALCHEMY_CONN"):
        print(f"[sledgehammer] {enc} does not set AIRFLOW__DATABASE__SQL_ALCHEMY_CONN, "
              f"so Airflow falls back to sql_alchemy_conn in {cfg}.", file=sys.stderr)


# The stage names the generated DAGs accept as trigger-conf booleans.
_STAGES = ("sim_rtl", "power_rtl", "syn", "sim_syn", "timing_syn", "formal_syn",
           "power_syn", "par", "sim_par", "timing_par", "formal_par",
           "power_par", "drc", "lvs", "pcb")


def _shown(task_id):
    """Whether run streaming and status list a task: the stages (in module groups, and pcb) and the mail."""
    return task_id.startswith("module_") or task_id in ("pcb", "notify_")


_FOREIGN_LIB_MARKERS = ("conda", "miniforge", "mamba", "pixi")


# Same rule as hammer.vlsi.pd_store._connect_timeout; importing that would load all of hammer.vlsi.
def _connect_timeout():
    try:
        seconds = float(os.environ.get("HAMMER_PG_CONNECT_TIMEOUT") or 10)
    except ValueError:
        return 10
    if math.isnan(seconds):
        return 10
    return 0 if seconds <= 0 or seconds > 2**31 - 1 else math.ceil(seconds)


def _airflow_env():
    """os.environ minus conda-style LD_LIBRARY_PATH entries, whose libcrypto breaks psycopg2.

    An unset or empty PGCONNECT_TIMEOUT becomes the cache's connect timeout.
    """
    env = dict(os.environ)
    ld = env.get("LD_LIBRARY_PATH")
    if ld:
        prefix = (env.get("CONDA_PREFIX") or "").rstrip("/")
        keep = [p for p in ld.split(os.pathsep)
                if p and not any(m in p.lower() for m in _FOREIGN_LIB_MARKERS)
                and not (prefix and (p == prefix or p.startswith(prefix + "/")))]
        if keep:
            env["LD_LIBRARY_PATH"] = os.pathsep.join(keep)
        else:
            del env["LD_LIBRARY_PATH"]
    if not env.get("PGCONNECT_TIMEOUT"):
        env["PGCONNECT_TIMEOUT"] = str(_connect_timeout())
    return env


def _airflow(*a, capture=True):
    try:
        r = subprocess.run([_venv_bin("airflow"), *a],
                           capture_output=capture, text=True, env=_airflow_env())
    except FileNotFoundError:
        _no_airflow_exit()
    return r.returncode, (r.stdout or ""), (r.stderr or "")


# Polls in a row, 30s apart, that may fail before `sledgehammer run` stops watching.
_WATCH_TRIES = 10
# Polls in a row that find no live scheduler before `sledgehammer run` warns that the run starts no new stage.
_NO_SCHEDULER_POLLS = 3
# Polls between scheduler checks while one is alive, since each check is another airflow command.
_SCHEDULER_CHECK_EVERY = 4


class _AirflowFailed(Exception):
    """An airflow command exited nonzero; the message is the line of its output that names the error."""


def _airflow_error(rc, out, err):
    import re
    lines = [l.strip() for l in (err or out).splitlines() if l.strip()]
    named = [l for l in lines if re.search(r"[\w.]+(Error|Exception)\b|\bERROR\b", l)]
    return (named or lines or [f"airflow exited with status {rc}"])[-1][:300]


def _run_state(dag_id, run_id):
    """The run's state, or None when airflow does not list it; raises _AirflowFailed when airflow fails."""
    rc, out, err = _airflow("dags", "list-runs", dag_id, "-o", "plain")
    if rc != 0:
        raise _AirflowFailed(_airflow_error(rc, out, err))
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == run_id:
            return parts[2]
    return None


def _scheduler_alive():
    """True or False from airflow jobs check, or None when airflow itself failed, e.g. with its database down."""
    rc, out, err = _airflow("jobs", "check", "--job-type", "SchedulerJob")
    if rc == 0:
        return True
    return False if "No alive jobs found" in err + out else None


def _task_states(dag_id, run_id):
    _, out, _ = _airflow("tasks", "states-for-dag-run", dag_id, run_id, "-o", "json")
    try:
        rows = json.loads(out)
    except ValueError:
        return {}
    return {r.get("task_id", ""): (r.get("state") or "")
            for r in rows if r.get("task_id")}


# Legacy make targets, in dash form, longest first so "formal-par" wins over "par".
_TARGET_STAGES = sorted(
    [st.replace("_", "-") for st in _STAGES], key=len, reverse=True)


def _parse_target(word):
    """Split a legacy make target into (stage, module, redo).

    Accepts what `make` accepted for a hierarchical flow -- `syn`,
    `par-RocketTile`, `redo-formal-syn-ScratchpadBank_1` -- so muscle memory
    from the Makefile carries over unchanged. Returns None when the word is
    not a target, in which case the caller falls through to the airflow
    passthrough.
    """
    redo = False
    w = word
    if w.startswith("redo-"):
        redo, w = True, w[len("redo-"):]
    for st in _TARGET_STAGES:
        if w == st:
            return st.replace("-", "_"), None, redo
        if w.startswith(st + "-"):
            mod = w[len(st) + 1:]
            # a module name, not another stage fragment
            if mod and not mod.startswith("to-"):
                return st.replace("-", "_"), mod, redo
    return None


def _airflow_upgrade_note():
    """The note for a venv whose Airflow is older than the one scripts/uv_setup.sh installs, else None."""
    import importlib.metadata
    import re
    import shlex
    try:
        installed = importlib.metadata.version("apache-airflow")
        with open(os.path.join(REPO, "scripts", "uv_setup.sh")) as f:
            pinned = re.search(r'AIRFLOW_VERSION="\$\{AIRFLOW_VERSION:-([0-9][0-9.]*)\}"', f.read()).group(1)
    except Exception:
        return None

    def parts(version):
        return tuple(int(n) for n in re.findall(r"\d+", version)[:3])

    if parts(installed) >= parts(pinned):
        return None
    setup = shlex.quote(os.path.join(REPO, "scripts", "uv_setup.sh"))
    return (f"[sledgehammer] this checkout uses Airflow {pinned}, but your venv has {installed}.\n"
            f"  Stop sledgehammer (Ctrl-C), run {setup}, then start sledgehammer again.")


# Well-known places a stack environment file may live, tried in order.
STACK_ENV_HOME = os.path.expanduser("~/.sledgehammer/env.sh")


def _find_stack_env():
    """The shell file that configures this stack, or None.

    Order: $SLEDGE_ENV_FILE, ~/.sledgehammer/env.sh, then a stack_env.sh found
    by walking up from the current directory. The last one means a workspace
    can carry its own stack without anyone configuring anything.
    """
    cand = os.environ.get("SLEDGE_ENV_FILE")
    if cand and os.path.isfile(cand):
        return cand
    if os.path.isfile(STACK_ENV_HOME):
        return STACK_ENV_HOME
    d = os.path.abspath(os.getcwd())
    while True:
        f = os.path.join(d, "stack_env.sh")
        if os.path.isfile(f):
            return f
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _load_stack_env():
    """Source the stack env file into this process, if one is found.

    Makes `sledgehammer par -t Top` work in a bare shell: the CLI configures
    itself instead of requiring `source stack_env.sh` first. Values already in
    the environment win, so an explicit export always beats the file. A no-op
    when the stack is already configured or no file exists.
    """
    if os.environ.get("AIRFLOW__DATABASE__SQL_ALCHEMY_CONN") and \
            os.environ.get("HAMMER_PG_HOST"):
        return None
    f = _find_stack_env()
    if not f:
        return None
    try:
        # run the file in a shell and diff the environment it produces
        res = subprocess.run(
            # the path goes in as $1, never into the script text, so a
            # directory name with quotes or $(...) cannot run as code
            ["bash", "-c", '_sledgehammer_env_file=$1; set --; set -a; '
             'source "$_sledgehammer_env_file" >/dev/null 2>&1; env -0', "_", f],
            capture_output=True, timeout=60)
        if res.returncode != 0:
            return None
        for chunk in res.stdout.split(b"\0"):
            if not chunk or b"=" not in chunk:
                continue
            k, v = chunk.decode("utf-8", "ignore").split("=", 1)
            # never override what the caller set explicitly
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        return None
    return f


def _dags_folder():
    """Where registered DAGs live, and how we knew: the same resolver the build links with."""
    from hammer.shell.dags_folder import resolve_dags_folder
    return resolve_dags_folder()


def _dag_obj_dir(dag_file, key="OBJ_DIR"):
    """OBJ_DIR (or another path, e.g. WORK_DIR) baked into a generated DAG, or None."""
    try:
        with open(dag_file) as f:
            for line in f:
                if line.startswith(key):
                    return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        return None
    return None


def _dag_supports_forceall(dag_file):
    """True if the generated DAG forces per stage (it knows the 'forceall' Param)."""
    try:
        with open(dag_file) as f:
            return "forceall" in f.read()
    except OSError:
        return True


def _dag_text(dag_file):
    try:
        with open(dag_file) as f:
            return f.read()
    except OSError:
        return ""


def _dag_has_sim_tests(dag_file):
    """True if the generated DAG runs sim test selections at all (a 'sim_tests' or per-stage tests Param)."""
    text = _dag_text(dag_file)
    return "'sim_tests': Param" in text or "'tests_sim_rtl': Param" in text


def _dag_has_stage_tests(dag_file):
    """True if the generated DAG takes a test selection per sim stage (the 'tests_sim_rtl' Param)."""
    return "'tests_sim_rtl': Param" in _dag_text(dag_file)


# --<level>-tests flag -> (sim stage, DAG conf key). The conf keys are deliberately not task ids.
_STAGE_TEST_FLAGS = (("rtl_tests", "sim_rtl", "tests_sim_rtl"), ("syn_tests", "sim_syn", "tests_sim_syn"),
                     ("par_tests", "sim_par", "tests_sim_par"))


def _dag_has_pcb(dag_file):
    """True if the generated DAG has the pcb task (it knows the 'pcb' Param)."""
    try:
        with open(dag_file) as f:
            return "'pcb': Param" in f.read()
    except OSError:
        return True


def _dags_for_cwd(dags_folder, user):
    """[(design, obj_dir)] for registered DAGs that build under the cwd or were generated from it.

    Lets `cd vlsi && sledgehammer par` find its own DAG with no flags and no
    Makefile, including one whose OBJ_DIR is on a scratch disk.
    """
    here = os.path.realpath(os.getcwd())
    hits = []
    try:
        names = sorted(os.listdir(dags_folder))
    except OSError:
        return hits
    for fn in names:
        if not (fn.startswith("sledgehammer_") and fn.endswith(f"_{user}.py")):
            continue
        path = os.path.join(dags_folder, fn)
        od = _dag_obj_dir(path)
        wd = _dag_obj_dir(path, "WORK_DIR")
        if od and ((os.path.realpath(od) + os.sep).startswith(here + os.sep)
                   or (wd and os.path.realpath(wd) == here)):
            hits.append((fn[len("sledgehammer_"):-len(f"_{user}.py")], od))
    return hits


def _infer_obj_dir():
    """Where the build lives when no registered DAG says so: $OBJ_DIR, else the only build/<x>.

    Never asks make: GNU make remakes included makefiles before it reads any
    goal, so even a probe would rebuild hammer.d and the DAG.
    """
    if os.environ.get("OBJ_DIR"):
        return os.environ["OBJ_DIR"], "$OBJ_DIR"
    if os.path.isdir("build"):
        subs = [d for d in sorted(os.listdir("build"))
                if os.path.isdir(os.path.join("build", d))]
        if len(subs) == 1:
            return os.path.abspath(os.path.join("build", subs[0])), "build/"
    return None, None


def _no_dag_exit(design, dag_file, dags_src):
    sys.exit(
        f"[sledgehammer] no DAG registered for {design}.\n"
        f"  looked for: {dag_file}\n"
        f"  (dags folder from {dags_src})\n"
        f"  Generate it first:\n"
        f"      cd <vlsi dir> && sledgehammer buildfile")


# Same name as hammer.vlsi.run_liveness.RUN_LOCK_NAME; importing that would load all of hammer.vlsi.
_RUN_LOCK_NAME = ".sledgehammer-run.lock"


def _check_run_lock(obj_dir):
    """Exit before triggering when another run that is, or may be, alive holds obj_dir."""
    if not os.path.exists(os.path.join(obj_dir, _RUN_LOCK_NAME)):
        return
    try:
        r = subprocess.run([sys.executable, "-m", "hammer.vlsi.run_liveness", obj_dir],
                           capture_output=True, text=True, env=_airflow_env(), timeout=120)
        got = json.loads(r.stdout.strip().splitlines()[-1])
        kind, text = got["kind"], got["text"]
    except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError):
        print(f"[sledgehammer] could not check whether another run holds {obj_dir}; "
              f"the run checks again when it starts.", file=sys.stderr)
        return
    if kind in ("live", "busy", "unknown"):
        sys.exit(f"[sledgehammer] {text}")
    if kind == "stale":
        print(f"[sledgehammer] {text}")


def _find_build(obj_dir_arg, top, user, dags_folder, dags_src):
    """(design, obj_dir, dag_id, dag_file, baked OBJ_DIR) of the build the flags or the cwd name, or exit."""
    # A registered DAG already carries its OBJ_DIR and design, baked in when it
    # was generated -- running one needs no Makefile and no working directory.
    # Explicit flags win; otherwise the DAG that builds under, or was generated
    # from, the cwd is the one meant.
    obj_dir = os.path.abspath(obj_dir_arg) if obj_dir_arg else None
    design = top
    if design and not obj_dir:
        named = os.path.join(dags_folder, f"sledgehammer_{design}_{user}.py")
        if not os.path.exists(named):
            _no_dag_exit(design, named, dags_src)
        got = _dag_obj_dir(named)
        if got:
            obj_dir, src = got, "the registered DAG"
    if not obj_dir and not design:
        hits = _dags_for_cwd(dags_folder, user)
        if len(hits) > 1:
            sys.exit(f"[sledgehammer] more than one registered DAG belongs to this directory: "
                     f"{', '.join(d for d, _ in hits)}. Pick one with -t <design>.")
        if hits:
            design, obj_dir, src = hits[0][0], hits[0][1], "the registered DAG"
    if not obj_dir:
        obj_dir, src = _infer_obj_dir()
        if not obj_dir:
            sys.exit("[sledgehammer] could not work out obj_dir. Pass "
                     "--obj_dir, or -t <top> for a DAG that is already "
                     "registered, or run from the vlsi directory.\n"
                     "  No DAG yet? Generate it first: cd <vlsi dir> && sledgehammer buildfile")
        obj_dir = os.path.abspath(obj_dir)
    if not obj_dir_arg:
        print(f"[sledgehammer] obj_dir from {src}: {obj_dir}")
    design = design or os.path.basename(obj_dir.rstrip("/"))
    dag_id = f"sledgehammer_{design}_{user}"
    dag_file = os.path.join(dags_folder, f"{dag_id}.py")

    if not os.path.exists(dag_file):
        _no_dag_exit(design, dag_file, dags_src)
    baked = _dag_obj_dir(dag_file)
    if baked and os.path.realpath(baked) != os.path.realpath(obj_dir) \
            and os.path.isfile(os.path.join(obj_dir, "hammer_dag.py")):
        sys.exit(
            f"[sledgehammer] {dag_id} is registered for {baked}, not {obj_dir}.\n"
            f"  Both builds are named {design}, and only the one generated last is registered.\n"
            f"  Regenerate the DAG from {obj_dir} (sledgehammer buildfile) to switch to it.")
    return design, obj_dir, dag_id, dag_file, baked


def _cmd_run(args) -> int:
    import argparse
    import getpass
    p = argparse.ArgumentParser(
        prog="sledgehammer run",
        description="Run flow stages through the DAG with hammer's flags.")
    p.add_argument("actions", nargs="+",
                   help=f"stages to run: {', '.join(_STAGES)} (dashes ok)")
    p.add_argument("--obj_dir", help="build directory; taken from the "
                   "registered DAG, or $OBJ_DIR / the only build/<x>, when omitted")
    # hammer spells the design's top module -t/--top; --design is our alias
    p.add_argument("-t", "--top", "--design", dest="top",
                   help="top module / design name (default: obj_dir basename)")
    p.add_argument("--module", action="append", default=[],
                   help="restrict to these modules (hierarchical flows)")
    # hammer's --force; --redo is the DAG conf key and stays as an alias
    p.add_argument("--force", "--redo", dest="force", action="store_true",
                   help="rerun the named stages even if nothing changed; "
                        "earlier stages keep their normal check")
    p.add_argument("--forceall", "--redo-all", dest="forceall", action="store_true",
                   help="rerun every stage this run executes, earlier ones included")
    p.add_argument("--local", action="store_true",
                   help="do not pull cached results from the PD store")
    p.add_argument("--tools",
                   help="tool config to build with, one of the DAG's Tools choices "
                        "(default: the one the DAG was generated with)")
    p.add_argument("--workspace")
    p.add_argument("--project")
    p.add_argument("--tests", action="append", default=[], metavar="SUITE[:TEST,...]",
                   help="sim.tests programs to run in every sim stage of this run (its <stage>_tests task); "
                        "may be repeated")
    for flag, stage, _ in _STAGE_TEST_FLAGS:
        p.add_argument("--" + flag.replace("_", "-"), dest=flag, action="append", default=[],
                       metavar="SUITE[:TEST,...]",
                       help=f"sim.tests programs to run for {stage.replace('_', '-')} only, instead of --tests; "
                            f"may be repeated")
    p.add_argument("--start_before_step", "--from_step", "--from-step",
                   dest="from_step")
    p.add_argument("--stop_after_step", "--to_step", "--to-step", dest="to_step")
    p.add_argument("--only_step", "--only-step", dest="only_step")
    p.add_argument("--steps_stage", "--steps-stage", dest="steps_stage",
                   choices=["syn", "par"], default=None,
                   help="stage the step flags apply to (default: the one of syn/par being run)")
    p.add_argument("--run-id")
    p.add_argument("--no-wait", action="store_true",
                   help="trigger and return; do not stream the run")
    a = p.parse_args(args)

    actions = [x.replace("-", "_") for x in a.actions]
    bad = [x for x in actions if x not in _STAGES]
    if bad:
        sys.exit(f"[sledgehammer] unknown stage(s): {', '.join(bad)}. "
                 f"Valid: {', '.join(_STAGES)}")
    # Step flags apply to whichever one of syn or par the run names, unless --steps-stage picks one.
    if (a.from_step or a.to_step or a.only_step) and a.steps_stage is None:
        named = [s for s in ("syn", "par") if s in actions]
        if len(named) != 1:
            sys.exit("[sledgehammer] --from_step/--to_step/--only_step apply to one stage, syn or par. "
                     "Say which with --steps-stage syn or --steps-stage par.")
        a.steps_stage = named[0]

    user = getpass.getuser()
    dags_folder, dags_src = _dags_folder()

    design, obj_dir, dag_id, dag_file, baked = _find_build(a.obj_dir, a.top, user, dags_folder, dags_src)

    if "pcb" in actions and not _dag_has_pcb(dag_file):
        sys.exit(f"[sledgehammer] {dag_file} predates the pcb stage, so asking it for pcb would run "
                 f"nothing. Regenerate it first (sledgehammer buildfile).")

    if a.tests:
        if not set(actions) & {"sim_rtl", "sim_syn", "sim_par"}:
            sys.exit("[sledgehammer] --tests needs a sim stage to run them: sim-rtl, sim-syn or sim-par.")
        if not _dag_has_sim_tests(dag_file):
            sys.exit(f"[sledgehammer] {dag_file} predates sim tests, so asking it for --tests would run "
                     f"nothing. Regenerate it first (sledgehammer buildfile).")
    for flag, stage, _ in _STAGE_TEST_FLAGS:
        if getattr(a, flag):
            option, name = "--" + flag.replace("_", "-"), stage.replace("_", "-")
            if stage not in actions:
                sys.exit(f"[sledgehammer] {option} needs {name} in this run.")
            if not _dag_has_stage_tests(dag_file):
                sys.exit(f"[sledgehammer] {dag_file} predates per-stage sim tests, so {option} would run "
                         f"nothing. Regenerate it first (sledgehammer buildfile), or use --tests.")

    if not a.workspace:
        _check_run_lock(baked or obj_dir)

    _airflow("dags", "unpause", dag_id)
    conf = {s: True for s in actions}
    if a.module:
        conf["modules"] = a.module
    if a.force or a.forceall:
        conf["redo"] = True
    if a.forceall:
        conf["forceall"] = True
    if a.force and not a.forceall and not _dag_supports_forceall(dag_file):
        print(f"[sledgehammer] {dag_file} predates per-stage --force, so it still forces "
              f"every stage this run executes; regenerate it (sledgehammer buildfile) to force "
              f"only {' '.join(actions)}.")
    if a.local:
        conf["local"] = True
    if a.tools:
        conf["tools"] = a.tools
    if a.workspace:
        conf["workspace"] = a.workspace
    if a.project:
        conf["project"] = a.project
    if a.tests:
        conf["sim_tests"] = a.tests
    for flag, _, key in _STAGE_TEST_FLAGS:
        if getattr(a, flag):
            conf[key] = getattr(a, flag)
    for k, v in (("from_step", a.from_step), ("to_step", a.to_step),
                 ("only_step", a.only_step)):
        if v:
            conf[k] = v
            conf["steps_stage"] = a.steps_stage
    run_id = a.run_id or f"cli_{int(time.time())}"
    rc, _, err = _airflow("dags", "trigger", dag_id, "-r", run_id,
                          "-c", json.dumps(conf))
    if rc != 0:
        sys.stderr.write(err)
        sys.exit("[sledgehammer] trigger failed")
    print(f"[sledgehammer] {dag_id} run {run_id} triggered: "
          f"{' '.join(actions)}")
    if a.no_wait:
        return 0

    print("[sledgehammer] streaming (Ctrl-C detaches; the run keeps going)")
    last = {}
    misses = 0
    polls = 0
    check_at = 1
    no_scheduler = 0
    try:
        while True:
            for t, s in sorted(_task_states(dag_id, run_id).items()):
                if not s or s == "skipped" or last.get(t) == s:
                    continue
                if _shown(t):
                    print(f"  [{time.strftime('%H:%M')}] "
                          f"{t.replace('module_', ''):42s} {s}")
                last[t] = s
            try:
                state = _run_state(dag_id, run_id)
                problem = "" if state else f"airflow does not list run {run_id}"
            except _AirflowFailed as e:
                state, problem = None, f"airflow could not list the runs: {e}"
            if state in ("success", "failed"):
                print(f"[sledgehammer] run {run_id}: {state.upper()}")
                return 0 if state == "success" else 1
            misses = misses + 1 if problem else 0
            if misses == 1:
                print(f"[sledgehammer] {problem}; trying again every 30s")
            if misses >= _WATCH_TRIES:
                print(f"[sledgehammer] stopped watching run {run_id} after {misses} tries in a row: {problem}\n"
                      f"  The run may still be going; check later with: sledgehammer status --design {design}",
                      file=sys.stderr)
                return 1
            polls += 1
            if not problem and polls >= check_at:
                alive = _scheduler_alive()
                check_at = polls + (_SCHEDULER_CHECK_EVERY if alive else 1)
                if alive is False:
                    no_scheduler += 1
                    if no_scheduler == _NO_SCHEDULER_POLLS:
                        print(f"[sledgehammer] no Airflow scheduler has been alive for over a minute, "
                              f"so run {run_id} starts no new stage.\n"
                              f"  A stage that is already running keeps going.\n"
                              f"  The lite stack restarts a stuck or crashed scheduler by itself.\n"
                              f"  If the stack is not running, start it with:  sledgehammer\n"
                              f"  If the run does not recover, stop it and free its directory with:  "
                              f"sledgehammer cancel {run_id}\n"
                              f"  Still watching; Ctrl-C here only detaches.")
                elif alive:
                    if no_scheduler >= _NO_SCHEDULER_POLLS:
                        print(f"[sledgehammer] an Airflow scheduler is alive again, so run {run_id} can move on")
                    no_scheduler = 0
            time.sleep(30)
    except KeyboardInterrupt:
        print(f"\n[sledgehammer] detached; check later with: "
              f"sledgehammer status --design {design}")
        return 0


def _cmd_buildfile(args) -> int:
    """Generate and register the DAG from the vlsi directory, as `make buildfile` does."""
    import getpass
    import re
    target, rest = None, []
    it = iter(args)
    for x in it:
        if x == "--target":
            target = next(it, None)
        elif x.startswith("--target="):
            target = x.split("=", 1)[1]
        else:
            rest.append(x)
    if not os.path.isfile("Makefile"):
        sys.exit("[sledgehammer] no Makefile here; run buildfile from the vlsi directory.")
    if not target:
        with open("Makefile", errors="replace") as f:
            text = f.read()

        def has(name):
            return re.search(rf"^{name}\s*::?(?![:=])", text, re.M)

        target = "build" if has("build") and not has("buildfile") else "buildfile"
    cmd = ["make", target, *rest]
    env = _airflow_env()
    # not realpath: the venv python is a symlink, and resolving it loses the venv
    bindir = os.path.dirname(sys.executable)
    env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
    env["VIRTUAL_ENV"] = os.path.dirname(bindir)
    if os.environ.get("SLEDGE_DRYRUN"):
        print(f"[dryrun] buildfile  PATH={bindir}:...  ->  {' '.join(cmd)}")
        return 0
    dags_folder, _ = _dags_folder()
    user = getpass.getuser()

    def cwd_dags():
        """{design: (obj_dir, stamp)} for this directory's DAGs; the stamp changes when a build relinks one."""
        out = {}
        for design, obj_dir in _dags_for_cwd(dags_folder, user):
            link = os.path.join(dags_folder, f"sledgehammer_{design}_{user}.py")
            try:
                ls, st = os.lstat(link), os.stat(link)
                out[design] = (obj_dir, (ls.st_ino, ls.st_mtime_ns, st.st_mtime_ns))
            except OSError:
                pass
        return out

    before = cwd_dags()
    rc = subprocess.run(cmd, env=env).returncode
    if rc != 0:
        return rc
    after = cwd_dags()
    built = sorted(d for d, (_, stamp) in after.items() if before.get(d, (None, None))[1] != stamp)
    if not built and after:
        print("[sledgehammer] make generated no DAG; registered for this directory:")
        for design, (obj_dir, _) in sorted(after.items()):
            print(f"  sledgehammer_{design}_{user} (obj_dir {obj_dir})")
        return 0
    if not built:
        print(f"[sledgehammer] make generated no DAG for this directory in {dags_folder}.\n"
              f"  Check that vlsi.core.build_system is sledgehammer (not make), and that\n"
              f"  vlsi.core.airflow_dags_folder, if set, is the folder Airflow reads.")
        return 0
    for design in built:
        print(f"[sledgehammer] registered sledgehammer_{design}_{user} (obj_dir {after[design][0]})")
    print("[sledgehammer] next: sledgehammer syn" + ("" if len(after) == 1 else f" -t {built[0]}"))
    return 0


def _cmd_status(args, list_only=False) -> int:
    import argparse
    import getpass
    p = argparse.ArgumentParser(prog="sledgehammer status")
    p.add_argument("--design")
    p.add_argument("--run-id")
    p.add_argument("-n", type=int, default=8)
    a = p.parse_args(args)
    user = getpass.getuser()
    if a.design:
        dag_ids = [f"sledgehammer_{a.design}_{user}"]
    else:
        _, out, _ = _airflow("dags", "list", "-o", "plain")
        # match the _<user> suffix, not a substring: user "u" must not see
        # sledgehammer_Top_uma. Airflow can list one DAG many times, so keep each once.
        dag_ids = list(dict.fromkeys(l.split()[0] for l in out.splitlines()
                                     if l.startswith("sledgehammer_") and l.split()[0].endswith(f"_{user}")))
    for dag_id in dag_ids:
        _, out, _ = _airflow("dags", "list-runs", dag_id, "-o", "plain")
        rows = [l.split() for l in out.splitlines()[1:] if l.split()]
        rows = [r for r in rows if len(r) >= 3][:a.n]
        if not rows:
            continue
        if list_only:
            for r in rows:
                print(f"  {dag_id[len('sledgehammer_'):-len('_' + user)]:18s} "
                      f"{r[1]:44s} {r[2]}")
            continue
        rid = a.run_id or rows[0][1]
        state = next((r[2] for r in rows if r[1] == rid), "?")
        print(f"{dag_id}  run {rid}: {state}")
        for t, s in sorted(_task_states(dag_id, rid).items()):
            if s and s != "skipped" and _shown(t):
                print(f"  {t.replace('module_', ''):44s} {s}")
    return 0


def main() -> int:
    _delegate_to_checkout_venv()
    args = sys.argv[1:]
    sub = args[0] if args else ""

    if sub == "postgres":
        from hammer.shell import sledgehammer_postgres
        return sledgehammer_postgres.main(args[1:])

    # Flow commands compose with an existing stack (stack_env, iris-db, ...):
    # respect AIRFLOW_HOME when the caller set one, default to the checkout.
    if sub in ("run", "status", "runs", "cancel"):
        loaded = _load_stack_env()
        if loaded:
            print(f"[sledgehammer] stack env from {loaded}")
        _note_foreign_airflow_home()
        os.environ.setdefault("AIRFLOW_HOME", REPO)
        _load_secrets()
        if sub == "run":
            return _cmd_run(args[1:])
        if sub == "cancel":
            from hammer.shell import sledgehammer_cancel
            return sledgehammer_cancel.main(args[1:])
        return _cmd_status(args[1:], list_only=(sub == "runs"))

    if sub in ("buildfile", "build"):
        loaded = _load_stack_env()
        if loaded:
            print(f"[sledgehammer] stack env from {loaded}")
        os.environ.setdefault("AIRFLOW_HOME", REPO)
        return _cmd_buildfile(args[1:])

    # Legacy make-target spelling: `sledgehammer par-RocketTile` is the same
    # request as `make par-RocketTile` was, and runs through the DAG.
    if sub and sub not in HELP_WORDS:
        parsed = _parse_target(sub)
        if parsed:
            stage, module, redo = parsed
            loaded = _load_stack_env()
            if loaded:
                print(f"[sledgehammer] stack env from {loaded}")
            _note_foreign_airflow_home()
            os.environ.setdefault("AIRFLOW_HOME", REPO)
            _load_secrets()
            fwd = [stage]
            if module:
                fwd += ["--module", module]
            if redo:
                fwd += ["--redo"]
            return _cmd_run(fwd + args[1:])
        if sub.startswith("hier-par-to-syn-"):
            print("[sledgehammer] the leaf-to-top bridge is a DAG edge -- it "
                  "runs automatically. Just ask for the top-level stage, e.g."
                  f"\n  sledgehammer par --obj_dir <obj_dir>")
            return 0

    # Pin AIRFLOW_HOME so the checkout's airflow.cfg is read, not the ~/airflow defaults on port 8080.
    os.environ["AIRFLOW_HOME"] = REPO

    if sub in HELP_WORDS:
        sys.stdout.write(__doc__)
        print(f"\nthis copy: {REPO} (python {sys.executable})")
        return 0

    if sub in LAUNCH_WORDS:
        note = _airflow_upgrade_note()
        if note:
            print(note, flush=True)
        if sub in ("lite", "full"):
            os.environ["SLEDGE_LITE"] = "1" if sub == "lite" else "0"
        # venv.sh sets up the BWRC tool environment that the workers inherit.
        cmd = ["bash", "-c", 'cd "$1" && shift && _sledgehammer_argv=("$@") && set -- && '
               'source ./venv.sh && exec "${_sledgehammer_argv[@]}"',
               "sledgehammer", REPO, sys.executable, LAUNCHER] + args[1:]
        if os.environ.get("SLEDGE_DRYRUN"):
            print(f"[dryrun] launch  "
                  f"SLEDGE_LITE={os.environ.get('SLEDGE_LITE', '(checkout default)')} "
                  f"AIRFLOW_HOME={os.environ['AIRFLOW_HOME']}  ->  {' '.join(cmd)}")
            return 0
        os.execvp("bash", cmd)

    # Otherwise pass straight through to the airflow CLI, secrets loaded first.
    # The stack env file applies here too; AIRFLOW_HOME stays pinned above.
    loaded = _load_stack_env()
    if loaded:
        print(f"[sledgehammer] stack env from {loaded}", file=sys.stderr)
    cmd = [_venv_bin("airflow")] + args
    if os.environ.get("SLEDGE_DRYRUN"):
        print(f"[dryrun] passthrough  AIRFLOW_HOME={os.environ['AIRFLOW_HOME']} "
              f"(secrets loaded)  ->  {' '.join(cmd)}")
        return 0
    _load_secrets()
    try:
        os.execve(cmd[0], cmd, _airflow_env())
    except FileNotFoundError:
        _no_airflow_exit()


if __name__ == "__main__":
    sys.exit(main())
