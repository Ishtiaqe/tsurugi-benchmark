"""Run only the read benchmark suite."""
import os
import runpy

os.environ["BENCHMARK_MODE"] = "read"
runpy.run_module("benchmark", run_name="__main__")
