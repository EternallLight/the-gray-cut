import hashlib
import io
import json
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from graycut import graphics_scenes
from graycut.cancel import Cancelled
from graycut.edits import load_history
from graycut.models import Asset, EditSegment, SpokenToken
from graycut.script_norm import normalize_script
from graycut.section_script import document
from graycut.server import BUSY, GRAPHICS_BEHIND, RpcError, Server
from graycut.store import atomic_write
from graycut.words import CorrectedWord
from test_plan_coverage_cli import SCRIPT, VOCABULARY, bundle, scripted

PARAMS = {'provider': 'fake', 'model': 'fake'}
LARGE = 'mlx-community/whisper-large-v3'


def opened(directory, **session):
    out = io.StringIO()
    server = Server(out)
    with patch('graycut.server.build_segments', side_effect=AssertionError('no takes, no alignment')):
        server.m_project_open({'project': directory, 'inputs': [], 'script': str(Path(directory) / 'script.md'),
                               'vocabulary': VOCABULARY, **session})
        server._align()
    return server, out


def refusal(server, directory):
    with patch('graycut.broll_run.run_provider', side_effect=AssertionError('provider called')):
        try:
            server._plan_coverage(PARAMS)
        except RpcError as exc:
            assert not (Path(directory) / 'coverage.json').exists()
            return exc.message
    raise AssertionError('plan.coverage did not refuse')


def planned(server, aid):
    with patch('graycut.broll_run.run_provider', side_effect=scripted(aid, [])):
        return server._plan_coverage(PARAMS)


def placed(timeline):
    return [(o['owner_section_id'], o['timeline_start']['num'], o['duration']['num'])
            for o in timeline.get('overlays', [])]


def committed(directory):
    return list(Path(directory, 'broll', 'runs').glob('*/result.json'))


def test_sections_carry_estimated_ranges_before_takes():
    from graycut.screencast_update import script_estimates
    with tempfile.TemporaryDirectory() as directory:
        bundle(directory)
        server, _ = opened(directory)
        estimates = script_estimates(SCRIPT)
        before = {str(p): p.read_bytes() for p in Path(directory).rglob('*') if p.is_file()}
        reply = server.m_broll_sections({})
        for section in reply['sections']:
            spans = sorted(estimates[i] for i in section['span_ids'] if i in estimates)
            ranges = reply['estimated_ranges'][section['id']]
            assert ranges and ranges[0]['start_frame'] == spans[0][0], ranges
            assert ranges[-1]['end_frame'] == spans[-1][1], ranges
            assert all(a['end_frame'] < b['start_frame'] for a, b in zip(ranges, ranges[1:])), ranges
        assert {str(p): p.read_bytes() for p in Path(directory).rglob('*') if p.is_file()} == before
        atomic_write(Path(directory)/'section-script.json', document('sections.md', '# Other\nDifferent words.'))
        assert 'estimated_ranges' not in server.m_broll_sections({})
        (Path(directory)/'section-script.json').unlink()
        built = with_takes(directory)
        assert 'estimated_ranges' not in built.m_broll_sections({})
    with tempfile.TemporaryDirectory() as directory:
        bundle(directory)
        script = Path(directory)/'script.md'
        script.write_text('# One\nFirst sentence. Second sentence. Third sentence.')
        server, _ = opened(directory)
        with patch('graycut.screencast_update.script_estimates', return_value={0: (0, 20), 1: (20, 40), 2: (40, 60)}):
            assert server.m_broll_sections({})['estimated_ranges'] == {
                'section:0': [dict(start_frame=0, end_frame=60)]}


def test_plan_writes_coverage_and_returns_the_counts():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, out = opened(directory)
        provider, options = scripted(aid, []), []

        def recorded(*args, **kwargs):
            options.append((kwargs['model'], kwargs['executable'], kwargs['effort']))
            return provider(*args, **kwargs)
        with patch('graycut.broll_run.run_provider', side_effect=recorded):
            result = server._plan_coverage({**PARAMS, 'executable': '/bin/fake', 'effort': 'low'})
        assert options == [('fake', '/bin/fake', 'low')] * 2, options
        coverage = Path(directory) / 'coverage.json'
        assert {k: result[k] for k in ('path', 'passages', 'verdicts', 'brief_path')} == {
            'path': str(coverage), 'passages': 2, 'verdicts': {'motion_graphics': 1, 'screencast': 1},
            'brief_path': str(Path(directory) / 'motion-graphics-brief.md')}, result
        assert (result['graphics'], result['cut_short']) == (
            {'seconds': 1.364, 'narration_s': 5.049, 'cap': 0.3}, 0), result
        assert result['record'] == {'path': str(Path(directory) / 'record-this.md'), 'items': 0, 'seconds': 0}, result
        data = Path(directory) / 'motion-graphics-brief.json'
        assert result['brief'] == {
            'path': result['brief_path'], 'json_path': str(data), 'plan': 'used', 'timing': 'estimated', 'scenes': 1,
            'not_found': [], 'split': [], 'graphics': result['graphics'], 'record': result['record']}, result['brief']
        assert [scene['id'] for scene in json.loads(data.read_text())['scenes']] == ['SceneOpenTheSettingsPage']
        assert set(server._edit_result()) <= set(result), set(server._edit_result()) - set(result)
        assert [p['verdict'] for p in json.loads(coverage.read_text())['passages']] == [
            'motion_graphics', 'screencast']
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        phases = sorted((e['params']['section_id'], e['params']['phase']) for e in events
                        if e.get('method') == 'broll.progress' and 'phase' in e['params'])
        assert phases == [('section:0', 'matching'), ('section:0', 'validated'),
                          ('section:1', 'matching'), ('section:1', 'validated')], events


def test_the_plan_reads_transcripts_made_with_the_session_settings():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory, model=LARGE, vocabulary='Kubernetes')
        server, _ = opened(directory, model=LARGE, vocabulary='Kubernetes')
        with patch('graycut.broll_run.run_provider', side_effect=scripted(aid, [])):
            result = server._plan_coverage(PARAMS)
        assert result['verdicts'] == {'motion_graphics': 1, 'screencast': 1}, result


def test_a_screencast_without_a_transcript_is_refused_before_the_provider_runs():
    with tempfile.TemporaryDirectory() as directory:
        bundle(directory)
        server, _ = opened(directory, model=LARGE)
        assert refusal(server, directory) == (
            'No switched-on screencast is ready yet. Wait for preparation to finish, then plan again. '
            'A screencast without sound needs a footage map first.')


def test_a_plan_is_refused_when_every_ready_screencast_is_switched_off():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, _ = opened(directory)
        server.m_media_enable({'media_id': aid, 'enabled': False})
        assert refusal(server, directory) == (
            'No switched-on screencast is ready yet. Wait for preparation to finish, then plan again. '
            'A screencast without sound needs a footage map first.')
        server.m_media_enable({'media_id': aid, 'enabled': True})
        assert planned(server, aid)['passages'] == 2


def test_the_app_cancel_stops_the_plan():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, _ = opened(directory)
        server._cancel.cancel()
        with patch('graycut.broll_run.run_provider', side_effect=scripted(aid, [])):
            try:
                server._plan_coverage(PARAMS)
            except Cancelled:
                pass
            else:
                raise AssertionError('a cancelled plan still ran')
        assert not (Path(directory) / 'coverage.json').exists()


def test_without_screencasts_it_refuses_with_the_reason():
    with tempfile.TemporaryDirectory() as directory:
        (Path(directory) / 'script.md').write_text(SCRIPT)
        (Path(directory) / 'project.json').write_text(json.dumps({'script': 'script.md'}))
        server, _ = opened(directory)
        assert refusal(server, directory) == 'Add a screencast first'


def test_without_takes_replace_script_swaps_the_project_script_and_keeps_plan_coverage():
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as elsewhere:
        bundle(directory)
        mapping = Path(directory) / 'section-script.json'
        atomic_write(mapping, document('old.md', '# Old\nAn old mapped line.'))
        server, _ = opened(directory)
        assert refusal(server, directory) == "Coverage plans the project's original script, but old.md replaced it"
        replacement = Path(elsewhere) / 'replacement.md'
        replacement.write_text('# Outro\nA brand new closing line.')
        server._cancel.cancel()
        with patch('graycut.server.build_segments', side_effect=AssertionError('no takes, no alignment')):
            result = server.m_script_replace({'path': str(replacement)})
        assert (Path(directory) / 'script.md').read_text() == '# Outro\nA brand new closing line.'
        assert not mapping.exists()
        assert [(s['id'], s['title']) for s in result['sections']] == [('section:0', 'Outro')], result['sections']
        assert 'timeline' in result and 'section_script_name' not in result, result.keys()
        assert result['capabilities']['plan_coverage'] is None, result['capabilities']
        assert server.m_broll_sections({})['capabilities']['plan_coverage'] is None


def test_without_takes_a_failed_realignment_restores_the_script_and_its_mapping():
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as elsewhere:
        bundle(directory)
        script, mapping = Path(directory) / 'script.md', Path(directory) / 'section-script.json'
        atomic_write(mapping, document('old.md', '# Old\nAn old mapped line.'))
        server, _ = opened(directory)
        before = script.read_bytes(), mapping.read_bytes()
        replacement = Path(elsewhere) / 'replacement.md'
        replacement.write_text('# Outro\nA brand new closing line.')
        with patch.object(server, '_align', side_effect=RuntimeError('alignment failed')):
            try:
                server.m_script_replace({'path': str(replacement)})
            except RuntimeError:
                pass
            else:
                raise AssertionError('the replacement did not fail')
        after = script.read_bytes(), mapping.exists() and mapping.read_bytes()
        assert after == before, after


def test_plan_without_takes_commits_one_undoable_op_and_writes_the_brief():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, _ = opened(directory)
        before = load_history(directory)
        result = planned(server, aid)
        history = load_history(directory)
        assert (len(history.ops), history.cursor) == (len(before.ops) + 1, before.cursor + 1), history
        op = history.ops[-1]
        assert (op['kind'], op['section_ids']) == ('broll_replace', ['section:0', 'section:1']), op
        assert [json.loads(path.read_text()) for path in committed(directory)] == [
            {k: v for k, v in op.items() if k != 'id'}]
        assert result['revision'] == history.revision and result['can_undo'], result
        assert placed(result['timeline']) == [('section:1', 290, 110)], result['timeline']
        audio = [c for c in result['timeline']['track_layout']['clips'] if c['kind'] == 'audio']
        assert [(c['asset_id'], c['suppressed']) for c in audio] == [(aid, True)], audio
        assert (Path(directory) / 'coverage.json').is_file()
        brief = Path(result['brief_path']).read_text()
        assert '- **BUILD**' in brief and '- **SKIP**' in brief, brief
        assert placed(server._move_history(-1)['timeline']) == []
        assert placed(server._move_history(1)['timeline']) == [('section:1', 290, 110)]


def full_disk(name):
    def write(path, data):
        if Path(path).name == name:
            raise OSError('disk full')
        atomic_write(path, data)
    return write


def edited_elsewhere(aid, other):
    provider = scripted(aid, [])

    def editing(name, prompt, tools, call, **kwargs):
        if json.loads(prompt.split('Context:\n')[1])['section']['title'] == 'Hook':
            other.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': aid,
                                 'track_id': 'v2', 'start_frame': 0})
        return provider(name, prompt, tools, call, **kwargs)
    return patch('graycut.broll_run.run_provider', side_effect=editing)


def failed_after_commit(directory, module, name):
    aid = bundle(directory)
    server, _ = opened(directory)
    (Path(directory) / name).unlink(missing_ok=True)
    with patch(f'graycut.{module}.atomic_write', side_effect=full_disk(name)):
        result = planned(server, aid)
    assert not (Path(directory) / name).exists()
    assert placed(result['timeline']) == [('section:1', 290, 110)], result['timeline']
    assert result['can_undo'] and set(server._edit_result()) <= set(result), result.keys()
    history = load_history(directory)
    assert server._session.history == history, (server._session.history.revision, history.revision)
    assert placed(server._move_history(-1)['timeline']) == []
    return result


def test_a_plan_that_fails_after_its_commit_still_moves_the_server_to_the_saved_revision():
    with tempfile.TemporaryDirectory() as directory:
        result = failed_after_commit(directory, 'broll_run', 'coverage.json')
        assert {k: result[k] for k in ('path', 'passages', 'verdicts', 'brief_path', 'warning')} == {
            'path': str(Path(directory) / 'coverage.json'), 'passages': 0, 'verdicts': {},
            'brief_path': str(Path(directory) / 'motion-graphics-brief.md'),
            'warning': 'The clips were placed, but coverage.json could not be saved: disk full'}, result


def test_a_brief_that_fails_after_the_plan_commits_returns_the_placed_clips_with_a_warning():
    with tempfile.TemporaryDirectory() as directory:
        result = failed_after_commit(directory, 'visual_brief', 'motion-graphics-brief.md')
        assert {k: result[k] for k in ('passages', 'verdicts', 'brief_path', 'warning')} == {
            'passages': 2, 'verdicts': {'motion_graphics': 1, 'screencast': 1},
            'brief_path': str(Path(directory) / 'motion-graphics-brief.md'),
            'warning': 'The clips were placed, but the motion-graphics brief or the record list could not be saved: '
                       'disk full'}, result
        assert not {'graphics', 'cut_short', 'record', 'brief'} & set(result), result
        assert (Path(directory) / 'record-this.md').is_file()
        assert (Path(directory) / 'motion-graphics-brief.json').is_file()


def test_a_record_list_that_fails_after_the_plan_commits_is_named_in_the_warning():
    with tempfile.TemporaryDirectory() as directory:
        result = failed_after_commit(directory, 'visual_brief', 'record-this.md')
        assert result['warning'] == ('The clips were placed, but the motion-graphics brief or the record list could '
                                     'not be saved: disk full'), result
        assert not {'graphics', 'cut_short', 'record'} & set(result), result
        assert (Path(directory) / 'motion-graphics-brief.md').is_file()


def test_an_edited_transcript_that_fails_after_the_plan_commits_returns_the_placed_clips_with_a_warning():
    with tempfile.TemporaryDirectory() as directory:
        result = failed_after_commit(directory, 'transcript', 'transcript.edited.md')
        assert {k: result[k] for k in ('passages', 'warning')} == {
            'passages': 2,
            'warning': 'The clips were placed, but the edited transcript or script could not be saved: disk full'}, result


def test_an_edit_saved_elsewhere_during_the_plan_rejects_the_plan_and_shows_that_edit():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, _ = opened(directory)
        other, _ = opened(directory)
        with edited_elsewhere(aid, other):
            try:
                result = server._plan_coverage(PARAMS)
            except RpcError as exc:
                assert exc.message == 'The edit changed since this run started', exc.message
            else:
                raise AssertionError(f'the rejected plan was reported as placed: {result.get("warning")}')
        history = load_history(directory)
        assert [op['kind'] for op in history.ops] == ['media_add', 'timeline_edit'], history.ops
        assert server._session.history == history, (server._session.history.revision, history.revision)
        clips = server._edit_result()['timeline']['track_layout']['clips']
        assert [(c['id'], c['origin_kind']) for c in clips] == [('placed:2', 'placed'), ('audio:placed:2', 'placed')], clips
        assert not (Path(directory) / 'coverage.json').exists()


def test_an_earlier_committed_plan_does_not_make_a_rejected_plan_look_placed():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, _ = opened(directory)
        planned(server, aid)
        other, _ = opened(directory)
        with edited_elsewhere(aid, other):
            try:
                result = server._plan_coverage(PARAMS)
            except RpcError as exc:
                assert exc.message == 'The edit changed since this run started', exc.message
            else:
                raise AssertionError(f'the rejected plan was reported as placed: {result.get("warning")}')
        assert [op['kind'] for op in load_history(directory).ops][1:] == ['broll_replace', 'timeline_edit']


def test_a_session_older_than_the_saved_history_is_refused_before_the_provider_runs():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, _ = opened(directory)
        other, _ = opened(directory)
        other.m_edits_apply({'kind': 'timeline_edit', 'action': 'place', 'asset_id': aid,
                             'track_id': 'v2', 'start_frame': 0})
        before = (Path(directory) / 'edits.json').read_bytes()
        with patch('graycut.broll_run.run_provider', side_effect=scripted(aid, [])) as provider:
            try:
                result = server._plan_coverage(PARAMS)
            except RpcError as exc:
                assert exc.message == 'The edit changed since this operation started; reload before applying it', exc.message
            else:
                raise AssertionError(f'a stale session planned: {result.get("warning")}')
        assert not provider.called
        assert (Path(directory) / 'edits.json').read_bytes() == before
        assert not committed(directory) and not (Path(directory) / 'coverage.json').exists()


def test_with_takes_an_edit_saved_elsewhere_does_not_hide_a_brief_failure():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server = with_takes(directory)
        without_pictures(server)
        other = with_takes(directory)
        with edited_elsewhere(aid, other), patch('graycut.visual_brief.atomic_write',
                                                 side_effect=full_disk('motion-graphics-brief.md')):
            try:
                result = server._plan_coverage(PARAMS)
            except OSError as exc:
                assert str(exc) == 'disk full', exc
            else:
                raise AssertionError(f'a plan that placed nothing was reported as placed: {result.get("warning")}')
        assert server._session.history == load_history(directory)


def test_a_script_edited_during_the_plan_stops_the_commit():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, _ = opened(directory)
        before = (Path(directory) / 'edits.json').read_bytes()
        provider = scripted(aid, [])

        def editing(*args, **kwargs):
            (Path(directory) / 'script.md').write_text(SCRIPT + '\nOne more sentence.\n')
            return provider(*args, **kwargs)
        with patch('graycut.broll_run.run_provider', side_effect=editing):
            try:
                server._plan_coverage(PARAMS)
            except RpcError as exc:
                assert exc.message == 'Script or source settings changed since this run started', exc.message
            else:
                raise AssertionError('the plan committed over an edited script')
        assert (Path(directory) / 'edits.json').read_bytes() == before
        assert not (Path(directory) / 'coverage.json').exists()


def test_a_second_plan_replaces_the_first_plans_clips():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, _ = opened(directory)
        planned(server, aid)
        result = planned(server, aid)
        assert placed(result['timeline']) == [('section:1', 290, 110)], result['timeline']
        assert [op['kind'] for op in load_history(directory).ops][-2:] == ['broll_replace'] * 2


def test_a_plan_after_a_script_swap_removes_clips_of_sections_the_script_lost():
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as elsewhere:
        aid = bundle(directory)
        server, _ = opened(directory)
        planned(server, aid)
        replacement = Path(elsewhere) / 'shorter.md'
        replacement.write_text('# Demo\n\nHere is the schema in action.\n')
        server.m_script_replace({'path': str(replacement)})
        result = planned(server, aid)
        assert placed(result['timeline']) == [('section:0', 0, 60)], result['timeline']
        op = load_history(directory).ops[-1]
        assert op['section_ids'] == ['section:0', 'section:1'], op
        assert {'section_id': 'section:1', 'clips': []} in op['results'], op['results']
        coverage = json.loads((Path(directory) / 'coverage.json').read_text())
        assert [p['span_id'] for p in coverage['passages']] == [0], coverage


def with_takes(directory, script=True):
    take = Path(directory) / '1.mp4'
    take.write_bytes(b'take')
    spans, tokens = normalize_script(SCRIPT)
    asset = Asset('1', str(take.resolve()), '1.mp4', 20, '30/1', '30/1', 30, 32, 32, 48000, 1, 'a' * 64)
    words = [CorrectedWord(token.idx, asset.id, span.span_id, i * 2 + 2 * k / (span.hi - span.lo),
                           i * 2 + 2 * (k + 1) / (span.hi - span.lo), span.text[token.char_lo:token.char_hi],
                           token.char_lo, token.char_hi)
             for i, span in enumerate(spans) for k, token in enumerate(tokens[span.lo:span.hi])]
    spoken = [SpokenToken(word.idx, asset.id, word.start, word.end, word.text, 1) for word in words]
    st = SimpleNamespace(assets=[asset], by_id={asset.id: asset}, spoken_by_asset={asset.id: spoken},
                         corrected={asset.id: words}, regions_by_asset={}, tokens=tokens,
                         script_sha=hashlib.sha256(SCRIPT.encode()).hexdigest(), spans=spans, attempts=[])
    base = [EditSegment(asset.id, span.span_id, i * 2, (i + 1) * 2, 0, 0, 1, seg_id=str(span.span_id))
            for i, span in enumerate(spans)]
    server = Server(io.StringIO())
    with patch('graycut.server.build_segments', return_value=(st, base, {s.span_id: s for s in spans}, {}, {})):
        server.m_project_open({'project': directory, 'inputs': [str(take)], 'vocabulary': VOCABULARY,
                               **({'script': str(Path(directory) / 'script.md')} if script else {})})
        server._align()
    return server


def without_pictures(server):
    for segment in list(server._last.segments):
        server.m_edits_apply({'op': {'kind': 'timeline_edit', 'action': 'unlink', 'clip_id': f'segment:{segment.seg_id}'}})
        server.m_edits_apply({'op': {'kind': 'timeline_edit', 'action': 'delete', 'clip_id': f'segment:{segment.seg_id}'}})
    assert server._last.segments == [] and server._session.inputs, server._last.segments


def test_plan_with_takes_commits_confident_picks_on_the_cut():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server = with_takes(directory)

        def picking(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            (a, b), = context['eligible']
            draft = {'unmatched': [{'start_frame': a, 'end_frame': b, 'reason': 'Greeting'}]}
            if context['section']['title'] == 'Demo':
                call('screencast_frames', {'asset_id': aid, 'start': 0, 'end': 2})
                draft = {'matches': [{'start_frame': lo, 'end_frame': hi, 'reason': 'Shows the schema', 'asset_id': aid,
                                      'source_in_s': source, 'source_out_s': source + 1, 'confidence': confidence}
                                     for lo, hi, source, confidence in ((a, (a + b) // 2, 0, 'confident'),
                                                                        ((a + b) // 2, b, 1, 'weak'))]}
            reply = call('section_draft', {'matches': [], 'unmatched': [], 'excluded': [], 'graphics': [], **draft})
            assert json.loads(reply['content'][0]['text'])['valid'], reply
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=picking):
            result = server._plan_coverage(PARAMS)
        assert placed(result['timeline']) == [('section:1', 60, 30)], result['timeline']
        assert result['can_undo'] and len(result['timeline']['segments']) == 2, result
        assert result['verdicts'] == {'talking_head': 1, 'weak': 1}, result
        result_file, = committed(directory)
        op = json.loads(result_file.read_text())
        demo = next(r for r in op['results'] if r['section_id'] == 'section:1')
        assert [m['confidence'] for m in demo['draft']['matches']] == ['confident', 'weak'], demo
        assert json.loads((Path(directory) / 'coverage.json').read_text())['run_id'] == result_file.parent.name
        assert result['brief']['timing'] == 'recorded', result['brief']


def test_plan_on_the_cut_plans_a_script_added_to_a_script_free_project():
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as elsewhere:
        bundle(directory)
        (Path(directory) / 'project.json').write_text(json.dumps({'vocabulary': VOCABULARY}))
        server = with_takes(directory, script=False)
        added = Path(elsewhere) / 'added.md'
        added.write_text(SCRIPT)
        server.m_script_replace({'path': str(added)})
        before = server._edit_result()['timeline']['segments']

        def unmatched(name, prompt, tools, call, **kwargs):
            context = json.loads(prompt.split('Context:\n')[1])
            reply = call('section_draft', {'matches': [], 'excluded': [], 'graphics': [], 'unmatched': [
                {'start_frame': a, 'end_frame': b, 'reason': 'Greeting'} for a, b in context['eligible']]})
            assert json.loads(reply['content'][0]['text'])['valid'], reply
            return {}
        with patch('graycut.broll_run.run_provider', side_effect=unmatched):
            result = server._plan_coverage(PARAMS)
        coverage = json.loads((Path(directory) / 'coverage.json').read_text())
        assert coverage['script_sha256'] == hashlib.sha256(SCRIPT.encode()).hexdigest(), coverage
        assert result['timeline']['segments'] == before, result['timeline']
        assert server._session.script is None
        assert server.m_motion_graphics_brief({})['plan'] == 'used'


def test_plan_on_the_cut_refuses_while_the_graphics_on_disk_are_newer():
    with tempfile.TemporaryDirectory() as directory:
        bundle(directory)
        server = with_takes(directory)
        server._last.behind = True
        before = (Path(directory) / 'edits.json').read_bytes()
        assert refusal(server, directory) == GRAPHICS_BEHIND
        assert (Path(directory) / 'edits.json').read_bytes() == before
        assert not committed(directory)


def test_plan_after_every_picture_was_deleted_commits_nothing():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server = with_takes(directory)
        without_pictures(server)
        before = (Path(directory) / 'edits.json').read_bytes()
        result = planned(server, aid)
        assert (Path(directory) / 'edits.json').read_bytes() == before
        assert not committed(directory)
        assert placed(result['timeline']) == [], result['timeline']


def test_replace_script_after_every_picture_was_deleted_keeps_the_script_file():
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as elsewhere:
        bundle(directory)
        server = with_takes(directory)
        without_pictures(server)
        replacement = Path(elsewhere) / 'replacement.md'
        replacement.write_text('# Outro\nA brand new closing line.')
        with patch('graycut.server.build_segments', side_effect=AssertionError('the takes were aligned again')):
            result = server.m_script_replace({'path': str(replacement)})
        assert (Path(directory) / 'script.md').read_text() == SCRIPT
        assert json.loads((Path(directory) / 'section-script.json').read_text())['filename'] == 'replacement.md'
        assert result['section_script_name'] == 'replacement.md', result.keys()


def test_replace_script_without_takes_leaves_a_script_outside_the_project_unchanged():
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as elsewhere:
        bundle(directory)
        (Path(directory) / 'project.json').write_text(json.dumps({'vocabulary': VOCABULARY}))
        shared = Path(elsewhere) / 'master.md'
        shared.write_text(SCRIPT)
        server, _ = opened(directory, script=str(shared))
        replacement = Path(elsewhere) / 'replacement.md'
        replacement.write_text('# Outro\nA brand new closing line.')
        result = server.m_script_replace({'path': str(replacement)})
        assert shared.read_text() == SCRIPT
        assert (Path(directory) / 'script.md').read_text() == SCRIPT
        assert json.loads((Path(directory) / 'section-script.json').read_text())['filename'] == 'replacement.md'
        assert result['section_script_name'] == 'replacement.md', result.keys()


def test_replace_script_without_takes_rewrites_the_copy_saved_after_a_run_with_an_outside_script():
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as elsewhere:
        bundle(directory)
        saved, meta = Path(directory) / 'script.md', Path(directory) / 'project.json'
        mapping = Path(directory) / 'section-script.json'
        saved.unlink()
        meta.write_text(json.dumps({'vocabulary': VOCABULARY}))
        picked = Path(elsewhere) / 'master.md'
        picked.write_text(SCRIPT)
        server, _ = opened(directory, script=str(picked))
        saved.write_bytes(picked.read_bytes())
        meta.write_text(json.dumps({'script': 'script.md', 'vocabulary': VOCABULARY}))
        replacement = Path(elsewhere) / 'replacement.md'
        replacement.write_text('# Outro\nA brand new closing line.')
        result = server.m_script_replace({'path': str(replacement)})
        assert saved.read_text() == '# Outro\nA brand new closing line.', saved.read_text()
        assert not mapping.exists(), mapping.read_text()
        assert picked.read_bytes() == SCRIPT.encode(), picked.read_bytes()
        assert 'section_script_name' not in result, result.keys()
        assert [cue['text'] for cue in server.m_transcript_get({})['cues']] == ['A brand new closing line.']
        reopened, _ = opened(directory)
        assert [cue['text'] for cue in reopened.m_transcript_get({})['cues']] == ['A brand new closing line.']
        sections = reopened.m_broll_sections({})
        assert [s['title'] for s in sections['sections']] == ['Outro'], sections['sections']
        assert sections['capabilities']['plan_coverage'] is None, sections['capabilities']


def test_xml_export_without_takes_needs_plan_clips_and_otio_stays_refused():
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as out:
        aid = bundle(directory)
        server, _ = opened(directory)
        xml, otio = Path(out) / 'cut.xml', Path(out) / 'cut.otio'

        def refused(params):
            try:
                server.m_export({**params, 'track_export': True})
            except RpcError as exc:
                return exc.message
            raise AssertionError(f'export did not refuse {params}')
        assert server.m_broll_sections({})['capabilities']['export'] == 'Add talking-head takes first'
        assert refused({'out_xml': str(xml)}) == 'Add talking-head takes first'
        planned(server, aid)
        assert server.m_broll_sections({})['capabilities']['export'] is None
        assert refused({'out_otio': str(otio)}) == 'Add talking-head takes first'
        assert server.m_export({'out_xml': str(xml), 'track_export': True})['xml'] == str(xml)
        audio = ET.parse(xml).getroot().findall('./sequence/media/audio/track/clipitem')
        assert [(c.findtext('name'), c.findtext('enabled')) for c in audio] == [('screen.mp4', 'FALSE')], audio
        assert not otio.exists()


def test_a_brief_asked_for_during_a_plan_is_refused_and_the_files_on_disk_are_that_plans():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, out = opened(directory)
        brief, record = Path(directory) / 'motion-graphics-brief.md', Path(directory) / 'record-this.md'
        brief.write_text('older brief')
        record.write_text('older list')
        entered, release, provider = threading.Event(), threading.Event(), scripted(aid, [])

        def held(*args, **kwargs):
            entered.set()
            assert release.wait(10)
            return provider(*args, **kwargs)

        def answer(rid):
            return next(m for m in map(json.loads, out.getvalue().splitlines()) if m.get('id') == rid)

        with patch('graycut.broll_run.run_provider', side_effect=held):
            server._dispatch({'id': 1, 'method': 'plan.coverage', 'params': PARAMS})
            try:
                assert entered.wait(10)
                server._dispatch({'id': 2, 'method': 'motion_graphics.brief'})
                refused = answer(2)['error']
                assert (refused['code'], refused['message']) == (
                    BUSY, 'motion_graphics.brief rejected: an operation is running'), refused
                assert (brief.read_text(), record.read_text()) == ('older brief', 'older list')
            finally:
                release.set()
                server._worker.join(20)
        plan = answer(1)['result']
        assert plan['passages'] == 2 and 'warning' not in plan, plan
        written = brief.read_bytes(), record.read_bytes()
        assert b'older' not in written[0] + written[1] and b'- **BUILD**' in written[0], written
        server._dispatch({'id': 3, 'method': 'motion_graphics.brief'})
        again = answer(3)['result']
        assert (again['plan'], again['record'], again['graphics']) == ('used', plan['record'], plan['graphics']), again
        assert (brief.read_bytes(), record.read_bytes()) == written


def test_the_method_runs_async():
    server = Server(io.StringIO())
    assert server._methods['plan.coverage'] == (server._plan_coverage, True)


def test_a_plan_drops_the_chat_scenes_file_and_a_failed_plan_keeps_it():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, _ = opened(directory)
        chat, script = Path(directory) / graphics_scenes.FILE, (Path(directory) / 'script.md').read_bytes()
        graphics_scenes.save(directory, script, [{'span_id': 1, 'verdict': 'motion_graphics', 'reason': graphics_scenes.ADDED,
                                                  'idea': 'Chat idea', 'mode': 'full'}], [])
        with patch('graycut.broll_run.run_provider', side_effect=OSError('provider down')):
            try:
                server._plan_coverage(PARAMS)
            except RpcError:
                pass
        assert chat.exists()
        planned(server, aid)
        assert not chat.exists()
        scenes = json.loads((Path(directory) / 'motion-graphics-brief.json').read_text())['scenes']
        assert [scene['idea'] for scene in scenes] == ['Title card'], scenes


def test_a_plan_drops_the_chat_scenes_file_under_the_state_lock():
    with tempfile.TemporaryDirectory() as directory:
        aid = bundle(directory)
        server, _ = opened(directory)
        held = []
        with patch.object(graphics_scenes, 'clear', side_effect=lambda project: held.append(server._state_lock._is_owned())):
            planned(server, aid)
        assert held == [True], held


if __name__ == '__main__':
    fns = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    for fn in fns:
        fn()
        print(f'ok  {fn.__name__}')
    print(f'\n{len(fns)} passed')
