"""Shows where the JavaScript hub's answer differs from Python's at one call of a recording:

    python3 hubs/j8/test/explain.py FILE INDEX      # runs replay.mjs on FILE, then compares the two answers
"""

import json
import os
import subprocess
import sys

import record

NODE = os.environ.get("NODE", "node")


def differences(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                yield f"{path}.{k}: only in JavaScript: {json.dumps(b[k])[:300]}"
            elif k not in b:
                yield f"{path}.{k}: only in Python: {json.dumps(a[k])[:300]}"
            else:
                yield from differences(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            yield from differences(x, y, f"{path}[{i}]")
    elif a != b or isinstance(a, bool) != isinstance(b, bool):
        yield f"{path}:\n   python     {json.dumps(a)[:700]}\n   javascript {json.dumps(b)[:700]}"


if __name__ == "__main__":
    path, index = sys.argv[1], int(sys.argv[2])
    first, ops = record.load(path)
    print("call:", json.dumps({k: v for k, v in ops[index].items() if k != "want"})[:1500])
    if ops[index]["op"] == "snapshot":
        print("after:", json.dumps({k: v for k, v in ops[index - 1].items() if k != "want"})[:1500])
    subprocess.run([NODE, os.path.join(os.path.dirname(os.path.abspath(__file__)), "replay.mjs"), path, "--first"], check=False)
    with open("/tmp/relay-j8-got.json", encoding="utf-8") as f:
        got = json.load(f)
    want = record.plain(record.replay(first, ops, until=index))
    for line in differences(want, got):
        print(line)
