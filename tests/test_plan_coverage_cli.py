import hashlib
import io
import json
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from broll_fixtures import tiny_media
from graycut import broll_media, graphics_scenes
from graycut.asr import TURBO
from graycut.cli import main
from graycut.edits import EditHistory, save_history
from graycut.script_norm import parse_vocabulary
from graycut.visual_brief import render_brief

SCRIPT = '# Hook\n\nOpen the settings page.\n\n# Demo\n\nHere is the schema in action with every field it holds.\n'
VOCABULARY = 'Schema, Settings'


def bundle(directory, model=TURBO, vocabulary=VOCABULARY):
    root = Path(directory)
    (root / 'script.md').write_text(SCRIPT)
    (root / 'project.json').write_text(json.dumps({'script': 'script.md', 'vocabulary': VOCABULARY}))
    ready, pending = broll_media.register_media(
        [tiny_media(root), tiny_media(root, 'other.mp4', color='red')], 'screencast', {}, 30)
    broll_media.seed_media(directory, [ready])
    save_history(directory, EditHistory().append({'kind': 'media_add', 'entries': [asdict(pending)]}), 0)
    cache, identity, _ = broll_media._screencast_identity(directory, ready, 'local', model,
                                                          parse_vocabulary(vocabulary))
    cache.mkdir(parents=True)
    (cache / 'transcript.json').write_text(json.dumps({
        'identity': identity, 'readiness': 'ready', 'regions': [],
        'words': [{'text': 'schema', 'start': 0.5, 'end': 1.0, 'confidence': 1}]}))
    return ready.asset.id


def cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


def scripted(aid, prompts):
    def provider(name, prompt, tools, call, **kwargs):
        prompts.append(prompt)
        context = json.loads(prompt.split('Context:\n')[1])
        spans = [{'start_frame': s['start_frame'], 'end_frame': s['end_frame']} for s in context['slots']]
        if context['section']['title'] == 'Hook':
            draft = {'graphics': [{**s, 'reason': 'Promise', 'mode': 'overlay', 'under': 'talking_head', 'idea': 'Title card'}
                                  for s in spans]}
        else:
            call('screencast_frames', {'asset_id': aid, 'start': 0, 'end': 2})
            draft = {'matches': [{**s, 'reason': 'Shows the schema', 'asset_id': aid, 'source_in_s': 0,
                                  'source_out_s': 2} for s in spans]}
        reply = call('section_draft', {'matches': [], 'unmatched': [], 'excluded': [], 'graphics': [], **draft})
        assert json.loads(reply['content'][0]['text'])['valid'], reply
        return {}
    return provider


def planned(directory):
    aid, prompts = bundle(directory), []
    with patch('graycut.broll_run.run_provider', side_effect=scripted(aid, prompts)):
        code, out, err = cli('plan-coverage', '--project', directory, '--provider', 'fake', '--model', 'fake')
    assert code == 0, err
    return aid, prompts, out, err


def test_plan_coverage_writes_a_plan_with_build_and_skip_runs():
    with tempfile.TemporaryDirectory() as directory:
        aid, prompts, out, err = planned(directory)
        coverage = Path(directory) / 'coverage.json'
        script = f'Script:\n{SCRIPT}\n\nScreencast transcripts:\n'
        assert len(prompts) == 2 and all(script in prompt for prompt in prompts), prompts
        assert out == (f'{coverage}\nGraphics: 1.4 s of 5.0 s narration, 27.0% (cap 30%)\n'
                       'Record list: 0 recordings for 0.0 s of narration\n'), out
        assert sorted(err.splitlines()) == ['section:0 matching', 'section:0 validated',
                                            'section:1 matching', 'section:1 validated'], err
        plan = json.loads(coverage.read_text())
        assert plan['script_sha256'] == hashlib.sha256(SCRIPT.encode()).hexdigest(), plan
        assert [(p['verdict'], p.get('asset')) for p in plan['passages']] == [
            ('motion_graphics', None), ('screencast', aid)], plan
        brief = render_brief(SCRIPT.encode(), plan)
        assert '- **BUILD** 0:00.000–0:01.364, span 0: "Open the settings page.". Build' in brief, brief
        assert '- **SKIP** ' in brief and f'`{aid}` 0:00.000–0:02.000' in brief, brief
        assert (Path(directory) / 'motion-graphics-brief.md').read_text() == brief
        data = json.loads((Path(directory) / 'motion-graphics-brief.json').read_text())
        assert (data['plan'], data['timing'], [scene['id'] for scene in data['scenes']]) == (
            'used', 'estimated', ['SceneOpenTheSettingsPage']), data
        assert (Path(directory) / 'record-this.md').read_text() == '# Record this\n\nNothing to record.\n'


def test_mg_brief_rejects_the_plan_once_the_script_changes():
    with tempfile.TemporaryDirectory() as directory:
        planned(directory)
        script, coverage = Path(directory) / 'script.md', str(Path(directory) / 'coverage.json')
        code, brief, err = cli('mg-brief', '--script', str(script), '--plan', coverage)
        assert code == 0 and '- **SKIP** ' in brief, err
        script.write_text(SCRIPT + '\nOne more sentence.\n')
        code, _, err = cli('mg-brief', '--script', str(script), '--plan', coverage)
        assert code == 2 and 'script_sha256 does not match' in err, (code, err)


def test_dry_run_reports_sections_and_screencasts_without_the_provider():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        argv = ['plan-coverage', '--project', directory, '--provider', 'fake', '--model', 'fake', '--dry-run']
        with patch('graycut.broll_run.run_provider', side_effect=AssertionError('provider called')):
            code, out, err = cli(*argv)
        assert code == 0, err
        transcript = f'## {aid} (3.0 s)\n0.5-1.0 schema'
        assert out.splitlines() == [
            'section:0 Hook: 1 sentence, 1.4 s at 0:00.000–0:01.364',
            'section:1 Demo: 1 sentence, 3.7 s at 0:09.654–0:13.339',
            'screen.mp4: ready',
            'other.mp4: not ready, pending',
            f'Transcript: {len(transcript)} of 180,000 characters',
            'Footage map: 0 of 180,000 characters',
            f'Would run: graycut plan-coverage --project {directory} --provider fake --model fake'], out
        assert not (Path(directory) / 'coverage.json').exists()
        assert not (Path(directory) / 'broll').exists()


def test_dry_run_names_a_switched_off_screencast_and_leaves_its_transcript_out():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        (Path(directory) / 'broll.json').write_text(json.dumps({'notes': '', 'selected_section_ids': [], 'screencasts_off': [aid]}))
        code, out, err = cli('plan-coverage', '--project', directory, '--provider', 'fake', '--model', 'fake', '--dry-run')
        assert code == 0, err
        assert out.splitlines()[2:5] == ['screen.mp4: switched off', 'other.mp4: not ready, pending',
                                         'Transcript: 0 of 180,000 characters'], out


def test_a_partial_run_keeps_the_other_sections_of_the_same_script_plan():
    def face(name, prompt, tools, call, **kwargs):
        slots = json.loads(prompt.split('Context:\n')[1])['slots']
        call('section_draft', {'matches': [], 'excluded': [], 'graphics': [], 'unmatched': [
            {'start_frame': s['start_frame'], 'end_frame': s['end_frame'], 'reason': 'Face'} for s in slots]})
        return {}

    def partial():
        with patch('graycut.broll_run.run_provider', side_effect=face):
            code, _, err = cli('plan-coverage', '--project', directory, '--provider', 'fake', '--model', 'fake',
                               '--sections', 'section:1')
        assert code == 0, err
        return json.loads(coverage.read_text())['passages']

    with tempfile.TemporaryDirectory() as directory:
        planned(directory)
        coverage = Path(directory) / 'coverage.json'
        hook, face_passage = json.loads(coverage.read_text())['passages'][0], {
            'span_id': 1, 'verdict': 'talking_head', 'reason': 'Face'}
        assert partial() == [hook, face_passage]
        other = json.dumps({**json.loads(coverage.read_text()), 'script_sha256': 'f' * 64})
        coverage.write_text(other)
        with patch('graycut.broll_run.run_provider', side_effect=AssertionError('provider called')):
            code, _, err = cli('plan-coverage', '--project', directory, '--provider', 'fake', '--model', 'fake',
                               '--sections', 'section:1')
        assert code == 2 and 'Tick every section.' in err, (code, err)
        assert coverage.read_text() == other
        coverage.write_text('{not json')
        assert partial() == [face_passage]


def test_unknown_section_fails_with_one_line():
    with tempfile.TemporaryDirectory() as directory:
        bundle(directory)
        code, out, err = cli('plan-coverage', '--project', directory, '--provider', 'fake', '--model', 'fake',
                             '--sections', 'section:9', '--dry-run')
        assert (code, out, err) == (2, '', 'plan-coverage failed: ValueError: Unknown section: section:9\n'), err


def test_a_plan_from_the_command_line_drops_the_chat_scenes_file_and_a_dry_run_keeps_it():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        chat = Path(directory) / graphics_scenes.FILE
        graphics_scenes.save(directory, SCRIPT.encode(), [], ['Hook/SceneOpenTheSettingsPage'])
        with patch('graycut.broll_run.run_provider', side_effect=scripted(aid, [])):
            code, _, err = cli('plan-coverage', '--project', directory, '--provider', 'fake', '--model', 'fake', '--dry-run')
            assert code == 0 and chat.exists(), err
            code, _, err = cli('plan-coverage', '--project', directory, '--provider', 'fake', '--model', 'fake')
        assert code == 0 and not chat.exists(), err


if __name__ == '__main__':
    fns = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    for fn in fns:
        fn()
        print(f'ok  {fn.__name__}')
    print(f'\n{len(fns)} passed')
