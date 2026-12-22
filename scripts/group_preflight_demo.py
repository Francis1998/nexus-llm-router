"""Record real CLI output and exit codes using synthetic settings."""

import json
import shlex
import subprocess  # noqa: S404
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from create_demo_gif import save_gif
from render_transcript_gif import FRAME_MS, Step, render_frames

ROOT = Path(__file__).resolve().parents[1]


def record() -> list[Step]:
    """Keep the demonstration independent of the operator's working directory and keys."""
    env = {
        "PYTHONPATH": str(ROOT / "src"),
        "NEXUS_MODEL_GROUPS": json.dumps({"support": ["gpt-6.3-astra", "kimi-k3.1-pro"]}),
        "OPENAI_API_KEY": "demo",
        "MOONSHOT_API_KEY": "demo",
    }
    steps = []
    with TemporaryDirectory() as tmp:
        for models, expected in [(None, 0), ("kimi-k3.1-pro", 1), ("gemini-4-carbon", 3)]:
            args = ["-m", "api.group_preflight"]
            if models:
                args.extend(["--models", json.dumps([models])])
            run = subprocess.run(  # noqa: S603
                [sys.executable, *args], env=env, cwd=tmp, capture_output=True, text=True
            )
            if run.returncode != expected or run.stderr:
                raise RuntimeError(f"Unexpected preflight result: {run.returncode} {run.stderr}")
            command = f'$ python {shlex.join(args)}; echo "exit=$?"'
            steps.append(Step(command, (*run.stdout.splitlines(), f"exit={run.returncode}")))
    return steps


if __name__ == "__main__":
    steps = record()
    for step in steps:
        print(step.command, *step.output, sep="\n")
    frames = render_frames(
        steps, "Nexus | Offline preflight | support: GPT first, Kimi second",
        width=900, rows=10, type_steps=4, font_size=16,
    )
    save_gif(ROOT / "assets/demo/group-preflight.gif", frames, FRAME_MS)
