"""Run the teacher stage with mini-swe-agent instead of the built-in WorkFactory loop.

Runs under its own virtualenv (mini-swe-agent needs litellm; the pipeline venv is not touched).
Each (model, task) gets a fresh copy of the frozen task environment and one persistent container.
The agent has a single `bash` tool; whatever non-empty files it leaves in /task/outputs are the deliverables.

Usage:
  python scripts/teacher_mswea.py --credentials ENV --agent-config config/mswea_teacher.yaml \
      --model deepseek-v4.1-flash-1017 --tasks tasks.json --output DIR [--image workfactory/runtime:v3] [--workers 10]
tasks.json is a list of original task directories (each holding status.json and seed.json).
"""
import argparse
import json
import os
import shutil
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def load_env(path):
    values = {}
    for line in Path(path).read_text().splitlines():
        if line.strip() and not line.lstrip().startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def usage_of(messages):
    """Token totals, the final context size and failed commands, read from the saved model responses."""
    total = {'prompt_tokens': 0, 'cached_tokens': 0, 'completion_tokens': 0, 'reasoning_tokens': 0}
    final_context = calls = failed = commands = 0
    returned = {}
    for message in messages:
        extra = message.get('extra') or {}
        if message.get('role') == 'tool':
            commands += 1
            failed += extra.get('returncode') not in (0, None) or bool(extra.get('exception_info'))
        response = extra.get('response')
        if not isinstance(response, dict):
            continue
        calls += 1
        use = response.get('usage') or {}
        prompt, completion = use.get('prompt_tokens') or 0, use.get('completion_tokens') or 0
        total['prompt_tokens'] += prompt
        total['completion_tokens'] += completion
        total['cached_tokens'] += (use.get('prompt_tokens_details') or {}).get('cached_tokens') or 0
        total['reasoning_tokens'] += (use.get('completion_tokens_details') or {}).get('reasoning_tokens') or 0
        final_context = prompt + completion
        name = response.get('model')
        returned[name] = returned.get(name, 0) + 1
    return {**total, 'final_context_tokens': final_context, 'model_calls': calls, 'commands': commands,
            'failed_commands': failed, 'returned_models': returned}


def main():
    p = argparse.ArgumentParser()
    for name in ('--credentials', '--agent-config', '--model', '--tasks', '--output'):
        p.add_argument(name, required=True)
    p.add_argument('--image', default='workfactory/runtime:v3')
    p.add_argument('--workers', type=int, default=10)
    p.add_argument('--memory', default='4g')
    p.add_argument('--cpus', default='2')
    p.add_argument('--pids', default='1024')
    a = p.parse_args()

    # The key goes to litellm through the environment only, so it is never part of a saved config.
    secret = load_env(a.credentials)
    os.environ['OPENAI_API_KEY'] = secret['OPENAI_API_KEY']
    os.environ['OPENAI_API_BASE'] = os.environ['OPENAI_BASE_URL'] = secret['OPENAI_BASE_URL']
    os.environ.setdefault('MSWEA_COST_TRACKING', 'ignore_errors')
    os.environ.setdefault('MSWEA_SILENT_STARTUP', '1')
    import yaml
    from minisweagent.agents.default import DefaultAgent
    from minisweagent.environments.docker import DockerEnvironment
    from minisweagent.models.litellm_model import LitellmModel

    settings = yaml.safe_load(Path(a.agent_config).read_text())
    dest = Path(a.output).resolve() / a.model
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy(a.agent_config, dest / 'agent_config.yaml')

    def one(source):
        source = Path(source)
        status = json.loads((source / 'status.json').read_text())
        task_id = json.loads((source / 'seed.json').read_text())['task_id']
        folder = dest / task_id
        record = folder / 'result.json'
        if record.exists():
            return json.loads(record.read_text())['state']
        if folder.exists():  # an interrupted run: keep it aside and start clean
            folder.rename(folder.with_name(folder.name + '-interrupted-' + str(int(time.time()))))
        workspace = folder / 'workspace'
        shutil.copytree(status['environment_path'], workspace)
        (workspace / 'outputs').mkdir(exist_ok=True)
        request = (workspace / 'REQUEST.txt').read_text()
        started = time.time()
        out = {'task_id': task_id, 'model': a.model, 'harness': 'mini-swe-agent', 'image': a.image, 'source': str(source)}
        environment = agent = None
        try:
            environment = DockerEnvironment(
                image=a.image, **settings.get('environment', {}),
                run_args=['--rm', '--network', 'none', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                          '--user', f'{os.getuid()}:{os.getgid()}', '--pids-limit', a.pids, '--memory', a.memory,
                          '--cpus', a.cpus, '--label', 'pipeline=workfactory-mswea',
                          '--mount', f'type=bind,src={workspace},dst=/task,readonly',
                          '--mount', f'type=bind,src={workspace / "outputs"},dst=/task/outputs'])
            model = LitellmModel(model_name='openai/' + a.model, **settings.get('model', {}))
            agent = DefaultAgent(model, environment, **settings['agent'], output_path=folder / 'trajectory.traj.json')
            final = agent.run(request)
            files = sorted(str(f.relative_to(workspace)) for f in (workspace / 'outputs').rglob('*') if f.is_file() and f.stat().st_size)
            out.update(exit_status=final.get('exit_status'), submission=(final.get('submission') or '')[:2000], deliverables=files,
                       state='complete' if final.get('exit_status') == 'Submitted' and files else 'rejected')
        except Exception as exc:
            out.update(state='error', reason=(type(exc).__name__ + ' ' + str(exc)).replace(secret['OPENAI_API_KEY'], '[REDACTED]')[:600],
                       traceback=traceback.format_exc()[-1500:].replace(secret['OPENAI_API_KEY'], '[REDACTED]'))
        finally:
            if environment is not None:
                environment.cleanup()
        if agent is not None:
            out.update(usage_of(agent.messages), steps=agent.n_calls)
        trajectory = folder / 'trajectory.traj.json'
        if trajectory.exists() and secret['OPENAI_API_KEY'] in trajectory.read_text():
            trajectory.write_text(trajectory.read_text().replace(secret['OPENAI_API_KEY'], '[REDACTED]'))
        out['seconds'] = round(time.time() - started, 1)
        record.write_text(json.dumps(out, ensure_ascii=False, indent=1))
        print(json.dumps({k: out.get(k) for k in ('task_id', 'state', 'exit_status', 'steps', 'final_context_tokens',
                                                  'completion_tokens', 'failed_commands', 'seconds', 'reason')}, ensure_ascii=False), flush=True)
        return out['state']

    with ThreadPoolExecutor(a.workers) as pool:
        results = list(pool.map(one, json.loads(Path(a.tasks).read_text())))
    print(json.dumps({'model': a.model, 'results': {k: results.count(k) for k in sorted(set(results))}}), flush=True)


if __name__ == '__main__':
    sys.exit(main())
