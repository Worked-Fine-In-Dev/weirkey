"""Scale a GPU pool for a training run only once Weirkey approves it.

Needs `weirkey` installed in the Airflow environment and a `weirkey_default` connection whose
host is the Weirkey URL and whose password is an agent token.
"""

from datetime import datetime

from airflow.sdk import dag, task

from weirkey.airflow import WeirkeyRequestOperator


@dag(schedule="@daily", start_date=datetime(2026, 1, 1), catchup=False)
def nightly_training() -> None:
    gpus = WeirkeyRequestOperator(
        task_id="gpus",
        system="{{ var.value.weirkey_ml_prod_system_id }}",
        action="kubernetes.scale",
        scope_resources=["deployment/gpu-pool"],
        scope_params={"replicas": 8},
        justification="nightly training run {{ run_id }}",
        execute_change=True,  # Weirkey scales the pool once approved
        decision_timeout=2 * 3600,
    )

    @task
    def train() -> None: ...

    gpus >> train()


nightly_training()
