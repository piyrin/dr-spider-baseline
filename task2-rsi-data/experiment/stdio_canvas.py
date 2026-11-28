"""Execute canvas atoms over a Python process owned by the Java course backend."""

from contextlib import redirect_stdout
import json
import sys

from serve_canvas import CanvasRuns, model_client


def main():
    runs = None
    for line in sys.stdin:
        try:
            request = json.loads(line)
            with redirect_stdout(sys.stderr):
                if runs is None:
                    runs = CanvasRuns(model_client())
                handle = {'begin': runs.begin, 'step': runs.step, 'finish': runs.finish_run}
                response = {'result': handle[request['action']](request['body'])}
        except Exception as error:
            response = {'error': f'{type(error).__name__}: {str(error)[:500]}'}
        print(json.dumps(response, ensure_ascii=False, default=repr), flush=True)


if __name__ == '__main__':
    main()
