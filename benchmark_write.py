"""Run only the write benchmark suite."""
import os
import runpy

os.environ["BENCHMARK_MODE"] = "write"
runpy.run_module("benchmark", run_name="__main__")
