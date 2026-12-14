"""Where the Brain's sweep finds its producers, readbacks and measures
(round 132, pass 3).

Every workstream fills its own module; none edits the engine (loops.py) or
this list. Each module in MODULES exports

  PRODUCERS   ((name, fn), ...)       what a scheduled pass reads
  READBACKS   {change kind: fn}       the live read of a recorded change
  MEASURES    {change kind: fn}       its before and after
  HOST_READS  (optional) host attribute names its readbacks may read

and only loop_producers exports ACTIONS (the automatic data repairs). The
contract is in loop_producers.py's docstring and PASS3-ENGINE.md.

load() never lets one broken module stop the others: a module that cannot
be imported, or that names a change kind another module already took, is
reported in errors and skipped, and the sweep says so.
"""
from __future__ import annotations

import importlib
import re

MODULES = ("loop_producers", "loop_search", "loop_setup", "loop_budget", "loop_launch", "loop_knowledge",
           "loop_reports", "loop_meta", "loop_creative", "loop_pass4", "loop_audit")
# A recommendation of these kinds is a person's work (an approval path to
# open, or a task on a platform screen); it is never an automatic action.
NEVER_ACTIONS = ("approved_path", "external_task")


def _module(name: str):
    try:
        return importlib.import_module(name)
    except ImportError:
        return importlib.import_module("portal." + name)


def load(errors: dict | None = None) -> tuple:
    """(PRODUCERS, ACTIONS, READBACKS, MEASURES) over every module in
    MODULES, in order."""
    errors = errors if errors is not None else {}
    producers, actions, readbacks, measures = [], {}, {}, {}
    names = set()
    for name in MODULES:
        try:
            mod = _module(name)
        except Exception as exc:  # noqa: BLE001 - one module failing is its own
            errors[f"registry:{name}"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            continue
        for pname, fn in tuple(getattr(mod, "PRODUCERS", ()) or ()):
            if pname in names:
                errors[f"registry:{name}:{pname}"] = "a producer of this name is already registered"
                continue
            names.add(pname)
            producers.append((pname, fn))
        if name == "loop_producers":
            actions.update({k: v for k, v in (getattr(mod, "ACTIONS", {}) or {}).items() if k not in NEVER_ACTIONS})
        for table, into in (("READBACKS", readbacks), ("MEASURES", measures)):
            for kind, fn in (getattr(mod, table, {}) or {}).items():
                if kind in into:
                    errors[f"registry:{name}:{table.lower()}:{kind}"] = "this change kind is already registered"
                    continue
                into[kind] = fn
    return tuple(producers), actions, readbacks, measures


_WRITER = re.compile(r"(write|apply|kick|mutate|post|send|save|delete|remove|publish|insert|update|create|set_|"
                     r"upload|execute|notify|offer|charge)", re.I)


def host_reads() -> tuple:
    """The host attribute names the registered readbacks may read, beyond
    loops.HOST_READS. A name that reads like a writer is never granted."""
    out = []
    for name in MODULES:
        try:
            mod = _module(name)
        except Exception:  # noqa: BLE001 - load() reports it
            continue
        for attr in getattr(mod, "HOST_READS", ()) or ():
            if isinstance(attr, str) and attr not in out and not _WRITER.search(attr):
                out.append(attr)
    return tuple(out)
