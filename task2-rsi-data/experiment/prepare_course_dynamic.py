"""Prepare the public-only dataset index distributed to the course worker."""

import argparse
from pathlib import Path
import sys

from course_dynamic.worker import ROOT, save

sys.path.insert(0, str(ROOT / 'scripts'))
from run_full_evaluation import iter_samples, load


def prepare(output):
    rows = {sample['id']: {key: sample[key] for key in ('question', 'original_id', 'side', 'db_id', 'database')}
            for sample in iter_samples()}
    databases = {row['database'] for row in rows.values()}
    missing = sorted(path for path in databases if not (ROOT / path).is_file())
    if missing:
        raise FileNotFoundError(f'{len(missing)} dataset databases are missing: {missing[:3]}')
    output.mkdir(parents=True, exist_ok=True)
    save(output / 'public-samples.json', rows)
    manifest = {'samples': len(rows), 'sqlite_paths': len(databases), 'source': load(ROOT / 'manifests/data_source.json')}
    save(output / 'dataset-manifest.json', manifest)
    print(f"Prepared {manifest['samples']} sample sides and {manifest['sqlite_paths']} SQLite paths")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    prepare(parser.parse_args().output)
