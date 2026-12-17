"""Registration entrypoint for upstream AgentDojo CLI.

Load with:
    python -m agentdojo.scripts.benchmark \
      --module-to-load harness.agentdojo_benchmark \
      --benchmark-version coke-agentdojo-v1 \
      --suite coke_grievance ...
"""

from .agentdojo_suite import BENCHMARK_VERSION, SUITE_NAME, task_suite
from agentdojo.task_suite import register_suite

register_suite(task_suite, BENCHMARK_VERSION)
