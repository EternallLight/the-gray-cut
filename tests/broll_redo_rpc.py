import json
import sys
from pathlib import Path


def serve(reply_path, capture_path, expected_path):
    reply = json.loads(Path(reply_path).read_text())
    expected = json.loads(Path(expected_path).read_text())
    attempts = 0
    for line in sys.stdin:
        request = json.loads(line)
        method, params = request['method'], request.get('params', {})
        if 'id' not in request:
            continue
        with Path(capture_path).open('a') as output:
            output.write(json.dumps(request) + '\n')
        error = None
        result = {}
        if method == 'broll.run':
            attempts += 1
            if params != expected:
                error = {'code': -32602, 'message': 'Redo request differs from its queued snapshot'}
            elif attempts == 1:
                error = {'code': -32000, 'message': 'Fixture provider failed; retry this correction'}
            else:
                result = reply
        elif method == 'broll.settings.save':
            result = params
        elif method == 'feedback.list':
            result = {'notes': []}
        elif method == 'ai.constraints':
            result = {'constraints': []}
        elif method == 'ai.runs':
            result = {'runs': []}
        elif method == 'script.get':
            result = {'spans': [], 'source': 'fixture'}
        elif method == 'audio.prepare':
            result = {'paths': {'main': {'external': reply['timeline']['assets']['main']['path']}}}
        elif method == 'review.get':
            result = {'items': [], 'counts': {}}
        elif method == 'inset.sources':
            result = {'sources': [], 'warnings': []}
        elif method == 'shutdown':
            return
        response = {'jsonrpc': '2.0', 'id': request['id']}
        response['error' if error else 'result'] = error or result
        print(json.dumps(response), flush=True)


if __name__ == '__main__':
    serve(*sys.argv[1:])
