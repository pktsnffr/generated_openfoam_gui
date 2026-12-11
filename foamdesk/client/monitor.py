"""Incremental OpenFOAM log parsing with bounded history."""

import re
from collections import defaultdict, deque

NUMBER = r"[-+0-9.eE]+"
TIME = re.compile(r"^Time = (" + NUMBER + r")\s*$")
RESIDUAL = re.compile(r"Solving for ([\w.]+), Initial residual = (" + NUMBER + ")")


class Monitor:
    def __init__(self):
        self.pending = ""
        self.time = 0.0
        self.series = defaultdict(lambda: deque(maxlen=10000))

    def feed(self, text):
        lines = (self.pending + text).split("\n")
        self.pending = lines.pop()
        for line in lines:
            match = TIME.search(line)
            if match:
                self.time = float(match[1])
            match = RESIDUAL.search(line)
            if match:
                self.series[match[1]].append((self.time, float(match[2])))
        return self.series


class TableMonitor:
    """Read scalar/vector function-object tables without transferring old samples."""

    def __init__(self):
        self.pending = ""
        self.series = defaultdict(lambda: deque(maxlen=10000))

    def feed(self, text):
        lines = (self.pending + text).split("\n")
        self.pending = lines.pop()
        for line in lines:
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            try:
                values = [
                    float(value) for value in line.replace("(", " ").replace(")", " ").split()
                ]
            except ValueError:
                continue
            for index, value in enumerate(values[1:], start=1):
                self.series[f"Column {index}"].append((values[0], value))
        return self.series
