"""Builds the game file list or reads the graph objects in a process of its own (started by
game_pull.run_job), so Blender stays responsive while it runs and can stop it outright. No bpy.

Talks over its standard streams, a JSON object per line:
  in  (one line)  {"job": "index" | "links", "settings": {...}, "index_dir": "...", "package": "..."}
  out             {"p": text, "f": fraction}           progress
                  {"ask": "publish"}                   before the graph links replace the old ones:
  in              "yes" | anything else                 kept only on "yes"
  in              "stop"                               stop at the next check
  out (last)      {"done": {...}} | {"error": text, "kind": "Cancelled" | "PullError" | "other"}
"""
import importlib.util
import json
import os
import sys
import threading
import time
import types


def _load_package(folder, name):
    pkg = types.ModuleType(name)
    pkg.__path__ = [folder]
    sys.modules[name] = pkg
    return pkg


def _module(folder, pkg, mod):
    spec = importlib.util.spec_from_file_location(pkg + "." + mod, os.path.join(folder, mod + ".py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules[pkg + "." + mod] = m
    spec.loader.exec_module(m)
    return m


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [x for x in sys.path if os.path.abspath(x or ".") != here]   # (the add-on's own files aren't modules to import by name)
    out = sys.stdout
    lock = threading.Lock()

    def send(obj):
        with lock:
            out.write(json.dumps(obj) + "\n")
            out.flush()
    req = json.loads(sys.stdin.readline())
    folder = os.path.dirname(os.path.abspath(__file__))
    pkg = "_afop_worker_pkg"
    _load_package(folder, pkg)
    GP = _module(folder, pkg, "game_pull")
    GP.SETTINGS.update(req.get("settings") or {})
    GP.INDEX_DIR[0] = req.get("index_dir") or ""

    stop = threading.Event()
    answers = []
    answered = threading.Event()

    def listen():                              # (the add-on's messages: "stop", or the answer asked for)
        for line in sys.stdin:
            line = line.strip()
            if line == "stop":
                stop.set()
            elif line:
                answers.append(line)
                answered.set()
        stop.set()                             # (the add-on is gone: stop, keep nothing new)
        answered.set()
    threading.Thread(target=listen, daemon=True).start()

    last = [0.0]

    def progress(text, frac):
        now = time.monotonic()
        if now - last[0] >= 0.1 or frac >= 1.0:
            last[0] = now
            send({"p": text, "f": frac})

    def publish_ok():
        send({"ask": "publish"})
        answered.wait()
        return bool(answers) and answers[-1] == "yes" and not stop.is_set()
    try:
        if req["job"] == "index":
            res = GP.build_index(progress, cancel=stop.is_set)
        elif req["job"] == "links":
            res = GP.build_links(progress, cancel=stop.is_set, publish_ok=publish_ok)
        else:
            raise ValueError("unknown job %r" % req["job"])
        send({"done": res})
    except GP.Cancelled as e:
        send({"error": str(e), "kind": "Cancelled"})
    except GP.PullError as e:
        send({"error": str(e), "kind": "PullError"})
    except BaseException as e:                 # noqa: BLE001
        import traceback
        send({"error": "%s: %s" % (type(e).__name__, e), "kind": "other", "trace": traceback.format_exc()})


if __name__ == "__main__":
    main()
