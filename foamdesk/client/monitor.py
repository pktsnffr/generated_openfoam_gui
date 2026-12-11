"""Incremental OpenFOAM log parsing with bounded history."""

import re
from collections import defaultdict, deque
from dataclasses import dataclass, field

NUMBER = r"[-+0-9.eE]+"
ITERATION = re.compile(r"^\s*(?:Time\s*=|PIMPLE:\s*Iteration\s+\d+)")
RESIDUAL = re.compile(r"Solving for ([^,\s]+), Initial residual = (" + NUMBER + ")")


class Monitor:
    def __init__(self):
        self.pending = ""
        self.iteration = 0
        self.new_iteration = True
        self.series = defaultdict(lambda: deque(maxlen=10000))

    def feed(self, text):
        lines = (self.pending + text).split("\n")
        self.pending = lines.pop()
        for line in lines:
            if ITERATION.match(line):
                self.new_iteration = True
            match = RESIDUAL.search(line)
            if match:
                if self.new_iteration:
                    self.iteration += 1
                    self.new_iteration = False
                samples = self.series[match[1]]
                if not samples or samples[-1][0] != self.iteration:
                    samples.append((self.iteration, float(match[2])))
        return self.series


@dataclass
class JobLog:
    offset: int = 0
    done: bool = False
    residuals: Monitor = field(default_factory=Monitor)
    text: deque = field(default_factory=lambda: deque(maxlen=32))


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
                values = [float(value) for value in re.split(r"[\s,()]+", line.strip(" \r\t,()"))]
            except ValueError:
                continue
            for index, value in enumerate(values[1:], start=1):
                self.series[f"Column {index}"].append((values[0], value))
        return self.series
