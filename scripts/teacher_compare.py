"""Run the teacher stage for a fixed task sample under one model, outside the main batch.

Each (model, task) gets its own directory, so nothing in the original run is touched.
No model fallback and a single try: the point is to compare models on equal terms.
Usage: python scripts/teacher_compare.py --config ENV --pipeline-config JSON --model M --tasks tasks.json --output DIR [--workers N]
tasks.json is a list of original task directories (each holding status.json and seed.json).
"""
import argparse, json, os, sys, time, traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workfactory.clients.pilot import load_config, read_json, save
from workfactory.pipeline.pipeline_config import load_policy
from workfactory.pipeline.batch_generate import teacher_segment
from workfactory.runtime.preflight import check_runtime


def main():
    p = argparse.ArgumentParser()
    for name in ('--config', '--pipeline-config', '--model', '--tasks', '--output'):
        p.add_argument(name, required=True)
    p.add_argument('--workers', type=int, default=10)
    p.add_argument('--api-mode', default='chat')
    a = p.parse_args()
    config = load_config(a.config); policy = load_policy(a.pipeline_config)
    check_runtime(policy)
    config.update(OPENAI_MODEL=a.model, OPENAI_API_MODE=a.api_mode, _POLICY=policy, _MODEL_FALLBACK=[], _MODEL_MODES={},
                  API_MAX_CONCURRENCY=str(policy['api_max_concurrency']), API_LIMIT_SCOPE='model')
    config.setdefault('MAX_OUTPUT_TOKENS', '65536'); config.setdefault('STREAM_RESPONSES', '1'); config.setdefault('TRANSPORT_ATTEMPTS', '3')
    dest = Path(a.output).resolve() / a.model; dest.mkdir(parents=True, exist_ok=True)

    def one(source):
        source = Path(source); status = read_json(source / 'status.json'); case = read_json(source / 'seed.json')
        folder = dest / case['task_id']; record = folder / 'result.json'
        if record.exists() and read_json(record).get('state') in ('complete', 'rejected', 'error'):
            return read_json(record)['state']
        if folder.exists():  # an interrupted run: keep it aside and start clean
            folder.rename(folder.with_name(folder.name + '-interrupted-' + str(int(time.time()))))
        folder.mkdir(parents=True)
        started = time.time()
        try:
            trajectory = teacher_segment(case, Path(status['environment_path']), read_json(status['plan_path']), folder, config)
            out = {'state': 'complete', 'trajectory': trajectory}
        except Exception as exc:
            reason = (type(exc).__name__ + ' ' + str(exc)).replace(config['OPENAI_API_KEY'], '[REDACTED]')[:500]
            out = {'state': 'rejected' if type(exc).__name__ == 'StageRejected' else 'error', 'reason': reason}
        out.update(task_id=case['task_id'], model=a.model, seconds=round(time.time() - started, 1), source=str(source))
        save(record, out)
        print(json.dumps(out, ensure_ascii=False), flush=True)
        return out['state']

    with ThreadPoolExecutor(a.workers) as pool:
        results = list(pool.map(one, json.loads(Path(a.tasks).read_text())))
    print(json.dumps({'model': a.model, 'results': {k: results.count(k) for k in sorted(set(results))}}), flush=True)


if __name__ == '__main__':
    main()
