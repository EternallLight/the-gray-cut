import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

from graycut.broll_run import coverage_from_results, result_path
from graycut.broll_sections import parse_sections
from graycut.broll_timeline import OverlayClip, apply_overlay_operation
from graycut.edits import EditHistory
from graycut.keep_mode import (candidate_sentences, effective_plan, hand_clips, map_picks,
                              occupied, open_ranges, seen_assets, sentence_maps, unedited_weak, weak_trims)
from graycut.models import Asset
from graycut.screencast_update import replay_update, screencast_clips, time_map, validate_update
from graycut.script_norm import normalize_script
from graycut.tracks import default_layout
from graycut.visual_brief import parse_plan, write_plan_files
from test_screencast_update import update


class KeepModeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.script = b'# Demo\nOpen settings.\nSave changes.'
        self.asset = Asset('screen', '/screen.mp4', 'screen.mp4', 100, '30/1', '30/1', 30,
                           1920, 1080, 48000, 1, 'a'*64)
        self.assets = {'screen': self.asset}
        self.media = [SimpleNamespace(id='screen', role='screencast', asset=self.asset)]
        self.clip = OverlayClip('broll:plan:section:0:0:0', 'screen', 10, 14, 0, 120, 1, 'section:0', 'plan')
        self.base = dict(schema_version=1, script_sha256=hashlib.sha256(self.script).hexdigest(), passages=[
            dict(span_id=0, verdict='weak', reason='old', record=dict(kind='app', where='Settings', what='Open settings')),
            dict(span_id=1, verdict='talking_head', reason='face')])
        (self.project/'coverage.json').write_text(json.dumps(self.base))

    def folder(self, identity, mode, status, assets=(), **data):
        directory = result_path(self.project, identity).parent
        directory.mkdir(parents=True, exist_ok=True)
        (directory/'capture.json').write_text(json.dumps(dict(mode=mode, source_labels=[{'asset_id': a} for a in assets])))
        (directory/'events.jsonl').write_text(json.dumps(dict(type='run_end', status=status))+'\n')
        for name, value in data.items():
            (directory/(name+'.json')).write_text(json.dumps(value))
        return directory

    def history(self):
        return EditHistory().append(dict(kind='broll_replace', run_id='plan', clips=[asdict(self.clip)]))

    def test_seen_assets_and_undo(self):
        self.folder('plan', 'plan', 'committed', ['A'])
        self.folder('keep', 'keep', 'picked', ['B'])
        self.folder('effect', 'emphasis', 'committed', ['C'])
        self.folder('failed', 'fill', 'failed', ['D'])
        self.folder('planned', 'plan', 'planned', ['E'])
        self.folder('nothing', 'keep', 'nothing_placed', ['F'])
        old = self.folder('old', 'plan', 'planned', ['G'])
        capture = json.loads((old/'capture.json').read_text())
        capture.pop('mode')
        capture['coverage_plan'] = {'reason': 'This run makes the plan'}
        (old/'capture.json').write_text(json.dumps(capture))
        h = self.history().append(dict(kind='screencast_update', run_id='effect', keep_run_id='keep'))
        self.assertEqual(seen_assets(self.project, h, ['section:0']), ({'section:0': {'A', 'B', 'E', 'F', 'G'}}, True))
        self.folder('offfill', 'fill', 'committed', ['H'])
        self.assertEqual(seen_assets(self.project, h.move(-1), ['section:0']), ({'section:0': {'A', 'E', 'F', 'G'}}, True))

    def test_effective_plan_changes_only_sentences_with_placed_footage(self):
        passage = dict(span_id=0, verdict='screencast', reason='new', asset='screen', source_in_s=0, source_out_s=1)
        keep = dict(coverage_sha256=hashlib.sha256((self.project/'coverage.json').read_bytes()).hexdigest(),
                    passages=[passage], resolved=[], placed=[])
        self.folder('keep', 'keep', 'picked', keep=keep)
        h = self.history().append(dict(kind='screencast_update', keep_run_id='keep'))
        self.assertEqual(effective_plan(self.project, h, self.script), self.base)
        changed = {**self.base['passages'][0], 'reason': 'new assessment',
                   'record': dict(kind='app', where='Another screen', what='A different request')}
        keep.update(passages=[changed])
        self.folder('keep', 'keep', 'picked', keep=keep)
        self.assertEqual(effective_plan(self.project, h, self.script), self.base)
        keep['placed'] = [0]
        self.folder('keep', 'keep', 'picked', keep=keep)
        self.assertEqual(effective_plan(self.project, h, self.script)['passages'][0], changed)
        keep.update(passages=[passage], resolved=[0])
        self.folder('keep', 'keep', 'picked', keep=keep)
        applied = effective_plan(self.project, h, self.script)
        self.assertEqual(applied['passages'][0], passage)
        self.assertEqual(effective_plan(self.project, h.move(-1), self.script), self.base)
        self.assertEqual(effective_plan(self.project, h.move(-1).move(1), self.script), applied)
        keep['coverage_sha256'] = 'wrong'
        self.folder('keep', 'keep', 'picked', keep=keep)
        self.assertEqual(effective_plan(self.project, h, self.script), self.base)
        self.assertIsNone(effective_plan(self.project, h, b'changed'))

    def test_seen_assets_follow_sections_in_old_and_new_captures(self):
        directory = self.folder('keep', 'keep', 'nothing_placed', ['screen'])
        path = directory/'capture.json'
        capture = json.loads(path.read_text())
        capture['sections'] = [{'id': 'section:0'}]
        path.write_text(json.dumps(capture))
        history = self.history()
        sections = ['section:0', 'section:1']
        self.assertEqual(seen_assets(self.project, history, sections), ({'section:0': {'screen'}, 'section:1': set()}, True))
        capture['sections'].append({'id': 'section:1'})
        capture['section_assets'] = {'section:0': ['screen'], 'section:1': []}
        path.write_text(json.dumps(capture))
        self.assertEqual(seen_assets(self.project, history, sections), ({'section:0': {'screen'}, 'section:1': set()}, True))
        capture.pop('section_assets')
        capture.pop('sections')
        path.write_text(json.dumps(capture))
        self.assertEqual(seen_assets(self.project, history, sections), ({'section:0': {'screen'}, 'section:1': {'screen'}}, True))

    def test_partial_placement_keeps_an_unanswered_request(self):
        passage = dict(span_id=0, verdict='screencast', reason='new', asset='screen', source_in_s=0, source_out_s=1)
        keep = dict(coverage_sha256=hashlib.sha256((self.project/'coverage.json').read_bytes()).hexdigest(),
                    passages=[passage], resolved=[], placed=[0])
        self.folder('keep', 'keep', 'picked', keep=keep)
        h = self.history().append(dict(kind='screencast_update', keep_run_id='keep'))
        actual = effective_plan(self.project, h, self.script)['passages'][0]
        self.assertEqual(actual, {**passage, 'verdict': 'weak', 'record': self.base['passages'][0]['record']})

    def test_weak_geometry_and_remainder(self):
        self.folder('plan', 'plan', 'committed', result={'results': [dict(section_id='section:0', draft={
            'matches': [dict(confidence='weak')]})]})
        views = screencast_clips(None, [self.clip], self.media)
        h = self.history()
        self.assertEqual(unedited_weak(self.project, h, views), {views[0]['id']})
        moved = {**views[0], 'start_frame': 50}
        self.assertEqual(unedited_weak(self.project, h, [moved]), set())
        move = {k: moved[k] for k in ('start_frame', 'duration_frames', 'source_in_s', 'source_out_s')}
        move['clip_id'] = moved['id']
        self.assertEqual(unedited_weak(self.project, h, [moved], [move]), {moved['id']})
        for change in ({'keyframes': [1]}, {'motion': {}}, {'origin': 'hand'}):
            self.assertEqual(unedited_weak(self.project, h, [{**views[0], **change}]), set())
        for track_id in ('v2', 'a3'):
            layout = default_layout([], [self.clip], self.assets)
            layout['baseline'] = deepcopy(layout)
            next(t for t in layout['tracks'] if t['id'] == track_id)['locked'] = True
            self.assertEqual(unedited_weak(self.project, h,
                screencast_clips(layout, [self.clip], self.media), layout=layout), set())
        trim = weak_trims(views, [replace(self.clip, start_frame=40, duration_frames=40)], {views[0]['id']}, 'keep', 30)
        piece = trim[0]['pieces'][1]
        h = h.append(update(trims=trim))
        remainder = {**views[0], **{k: v for k, v in piece.items() if k != 'clip_id'}, 'id': piece['clip_id']}
        self.assertEqual(unedited_weak(self.project, h, [remainder]), {piece['clip_id']})

    def test_keep_drops_short_weak_remainders_with_their_linked_audio(self):
        layout = default_layout([], [self.clip], self.assets)
        layout['baseline'] = deepcopy(layout)
        views = screencast_clips(layout, [self.clip], self.media)
        new = replace(self.clip, clip_id='broll:new:section:0:0:0', run_id='new', start_frame=14,
                      duration_frames=91, source_in_s=20, source_out_s=20+91/30)
        trims = weak_trims(views, [new], {views[0]['id']}, 'new', 30)
        after, _, _ = replay_update(layout, [], [self.clip],
            update(clips=[asdict(new)], trims=trims, keep_run_id='new'), self.assets, 30, self.media)
        remains = {c['id']: (c['start_frame'], c['duration_frames']) for c in after['clips']
                   if c['origin_id'].startswith(self.clip.clip_id)}
        self.assertEqual(remains, {identity: (105, 15) for identity in [views[0]['id'], *views[0]['audio']]})

    def test_automatic_updates_do_not_make_hand_split_clips_replaceable(self):
        self.folder('plan', 'plan', 'committed', result={'results': [dict(section_id='section:0',
            draft={'matches': [dict(confidence='weak')]})]})
        split = dict(kind='overlay_split', id=2, clip_id=self.clip.clip_id, at_frame=60)
        piece = replace(apply_overlay_operation([self.clip], split, self.assets, 30)[1], start_frame=90)
        views = screencast_clips(None, [piece], self.media)
        history = self.history().append(split)
        move = dict(clip_id=views[0]['id'], **{k: views[0][k] for k in
                    ('start_frame', 'duration_frames', 'source_in_s', 'source_out_s')})
        moved = history.append(update(moves=[move]))
        replacement = replace(self.clip, clip_id='new', source_in_s=20, source_out_s=21,
                              start_frame=105, duration_frames=30)
        trims = weak_trims(views, [replacement], {views[0]['id']}, 'legacy', 30)
        remainder = trims[0]['pieces'][0]
        trimmed = {**views[0], **{k: v for k, v in remainder.items() if k != 'clip_id'},
                   'id': remainder['clip_id']}
        for name, edits, clips, extra in (('saved move', moved, views, ()),
                ('pending move', history, views, [move]),
                ('old trim', moved.append(update(trims=trims)), [trimmed], ())):
            with self.subTest(update=name):
                self.assertEqual(unedited_weak(self.project, edits, clips, extra), set())

    def test_keep_preserves_every_hand_setting_on_weak_clips(self):
        self.folder('plan', 'plan', 'committed', result={'results': [dict(section_id='section:0',
            draft={'matches': [dict(confidence='weak')]})]})
        effect = dict(id='z', kind='zoom', enabled=False, in_s=10, out_s=14,
                      rect=[0, 0, .5, .5], stays_in=False)
        changes = dict(opacity=.35, visible=False, video_fade_in_frames=15,
            video_fade_out_frames=15, effects=[effect], talking_head=False,
            motion=dict(offset_x=10, offset_y=0, scale=1), keyframes={'opacity': [[10, .5]]},
            speed=2, track_id='v3', start_frame=1, duration_frames=119, source_in_s=11,
            source_out_s=15, link_id=None)
        audio_changes = dict(suppressed=False, audio_fade_in_frames=15,
                             audio_fade_out_frames=15, track_id='a2', link_id=None)
        for kind, fields in (('video', changes), ('audio', audio_changes)):
            for field, value in fields.items():
                with self.subTest(kind=kind, field=field):
                    layout = default_layout([], [self.clip], self.assets)
                    layout['baseline'] = deepcopy(layout)
                    component = next(c for c in layout['clips'] if c['kind'] == kind)
                    component[field] = value
                    views = screencast_clips(layout, [self.clip], self.media)
                    weak = unedited_weak(self.project, self.history(), views, layout=layout)
                    self.assertEqual(weak, set())
                    new = replace(self.clip, clip_id='broll:new:section:0:0:0', run_id='new',
                                  source_in_s=20, source_out_s=24)
                    trims = weak_trims(views, [new], weak, 'new', 30)
                    self.assertEqual(trims, [])
                    if field not in ('speed', 'duration_frames', 'source_in_s', 'source_out_s'):
                        after, _, _ = replay_update(layout, [], [self.clip],
                            update(clips=[asdict(new)], trims=trims, keep_run_id='new'),
                            self.assets, 30, self.media)
                        self.assertIn(component, after['clips'])

    def test_keep_uses_saved_ai_settings_after_layout_baseline_changes(self):
        self.folder('plan', 'plan', 'committed', result={'results': [dict(section_id='section:0',
            draft={'matches': [dict(confidence='weak')]})]})
        layout = default_layout([], [self.clip], self.assets)
        layout['clips'][0]['opacity'] = .35
        layout['baseline'] = deepcopy(layout)
        views = screencast_clips(layout, [replace(self.clip, opacity=.35)], self.media)
        self.assertEqual(unedited_weak(self.project, self.history(), views, layout=layout), set())
        self.clip = replace(self.clip, opacity=.35)
        self.assertEqual(unedited_weak(self.project, self.history(), views, layout=layout), {views[0]['id']})
        effect = dict(clip_id=views[0]['id'], effects=[dict(id='z', kind='zoom', enabled=False,
            in_s=10, out_s=14, rect=[0, 0, .5, .5], stays_in=False)], talking_head=False)
        history = self.history().append(update(effects=[effect]))
        layout['clips'][0].update({k: v for k, v in effect.items() if k != 'clip_id'})
        views = screencast_clips(layout, [self.clip], self.media)
        self.assertEqual(unedited_weak(self.project, history, views, layout=layout), {views[0]['id']})
        for track_id in ('v2', 'a3'):
            for field, value in dict(locked=True, muted=True, visible=False, gain_db=-6).items():
                with self.subTest(track=track_id, field=field):
                    changed = deepcopy(layout)
                    next(t for t in changed['tracks'] if t['id'] == track_id)[field] = value
                    self.assertEqual(unedited_weak(self.project, history, views, layout=changed), set())

    def test_candidates_open_ranges_and_mapping(self):
        sections = parse_sections(self.script.decode(), normalize_script(self.script.decode())[0])
        candidates = candidate_sentences(self.base, sections, {0: (0, 120), 1: (120, 180)})
        self.assertEqual(candidates, [('section:0', 0, 0, 120)])
        self.assertEqual(open_ranges(candidates, [('hand', 0, 30), ('weak', 30, 120)], {'weak'}), {0: [(30, 120)]})
        mapping = time_map({0: (0, 120)}, {0: (60, 180)})
        picks, dropped = map_picks([self.clip], mapping, [('hand', 100, 130)], set(), self.assets)
        self.assertEqual([(c.start_frame, c.duration_frames) for c in picks], [(60, 40), (130, 50)])
        self.assertEqual([c.clip_id.rsplit(':', 1)[1] for c in picks], ['0', '1'])
        self.assertEqual(dropped, [])
        self.assertEqual(map_picks([self.clip], None, [], set(), self.assets)[0], [self.clip])
        picks, dropped = map_picks([replace(self.clip, source_in_s=99, source_out_s=103)], None, [], set(), self.assets)
        self.assertEqual(picks[0].duration_frames, 30)
        picks, dropped = map_picks([self.clip], None, [('hand', 0, 120)], set(), self.assets)
        self.assertEqual((picks, dropped), ([], [self.clip.clip_id]))

    def test_a_sentence_split_on_the_cut_keeps_its_weak_part_and_record(self):
        record = dict(kind='app', where='Settings', what='Open settings')
        match = dict(asset_id='screen', reason='Shows it', source_in_s=0, source_out_s=1)
        draft = dict(matches=[dict(match, start_frame=0, end_frame=40, confidence='confident'),
                              dict(match, start_frame=40, end_frame=60, confidence='weak'),
                              dict(match, start_frame=60, end_frame=100, confidence='confident')],
                     unmatched=[dict(start_frame=100, end_frame=120, reason='Face', record=record)])
        words = [(0, 30, 'Open', 0), (30, 60, 'settings.', 0), (60, 90, 'Save', 1), (90, 120, 'changes.', 1)]
        plan = coverage_from_results([dict(draft=draft)], words, hashlib.sha256(self.script).hexdigest())
        sections = parse_sections(self.script.decode(), normalize_script(self.script.decode())[0])
        self.assertEqual(candidate_sentences(plan, sections, {0: (0, 60), 1: (60, 120)}),
                         [('section:0', 0, 0, 60), ('section:0', 1, 60, 120)])
        self.assertEqual([p.get('record') for p in plan['passages']], [None, record])
        self.assertEqual(set(parse_plan(plan, self.script, {0, 1})), {0, 1})

    def test_sentence_maps_follow_reordered_bounds_and_skip_empty_sentences(self):
        maps = sentence_maps({0: (0, 41), 1: (200, 250), 2: (260, 300)},
                             {0: (1815, 1929), 1: (915, 1029), 2: (1200, 1200)})
        self.assertEqual(set(maps), {0, 1})
        self.assertEqual((maps[0].to_real(0), maps[0].to_real(41)), (1815, 1929))
        self.assertEqual((maps[1].to_estimate(915), maps[1].to_estimate(1029)), (200, 250))

    def test_trims_replay_all_clip_forms_and_effects(self):
        for form in ('overlay', 'layout', 'manual', 'split', 'placed', 'copy', 'audio'):
            with self.subTest(form=form):
                old = replace(self.clip, clip_id=self.clip.clip_id+'~x:right') if form == 'split' else self.clip
                overlays = [old]
                layout = None if form == 'overlay' else default_layout([], overlays, self.assets)
                if layout:
                    layout['baseline'] = deepcopy(layout)
                    for c in layout['clips']:
                        if form == 'manual':
                            c['manual'] = True
                        if form in ('placed', 'copy'):
                            c.update(id=form+':'+c['id'], origin_kind='placed')
                views = screencast_clips(layout, overlays, self.media)
                new = replace(self.clip, clip_id='broll:new:section:0:0:0', run_id='new', start_frame=40,
                              duration_frames=40, source_in_s=20, source_out_s=20+40/30)
                trims = weak_trims(views, [new], {views[0]['id']}, 'new', 30)
                self.assertEqual(len(trims), 1+len(views[0]['audio']))
                self.assertEqual([p['duration_frames'] for p in trims[0]['pieces']], [40, 40])
                op = update(clips=[asdict(new)], trims=trims, keep_run_id='new')
                result, _, clips = replay_update(layout, [], overlays, op, self.assets, 30, self.media)
                actual = occupied(result, clips)
                self.assertEqual(sorted((a, b) for _, a, b in actual), [(0, 40), (40, 80), (80, 120)])
                self.assertEqual(trims[0]['pieces'][1]['clip_id'], views[0]['id']+'~new:right')
                if layout:
                    locked = deepcopy(layout)
                    next(t for t in locked['tracks'] if t['id'] == 'v2')['locked'] = True
                    with self.assertRaises(ValueError):
                        replay_update(locked, [], overlays, op, self.assets, 30, self.media)
        views = screencast_clips(None, [self.clip], self.media)
        self.assertEqual(weak_trims(views, [self.clip], {views[0]['id']}, 'new', 30)[0]['pieces'], [])

    def test_validation_and_protected_empty_passage(self):
        op = update(clips=[asdict(replace(self.clip, run_id='new'))], trims=[], keep_run_id='new')
        validate_update(op)
        for bad in ({'unknown': 1}, {'keep_run_id': 'other'}, {'fill': {}}, {'trims': [dict(clip_id='one', pieces=[])],
                    'moves': [dict(clip_id='one', start_frame=0, duration_frames=1, source_in_s=0, source_out_s=1/30)]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_update({**op, **bad})
        self.assertEqual(coverage_from_results([dict(draft={})], [(0, 30, '', 0)], 'sha')['passages'], [])

    def test_record_times_and_unchanged_writes(self):
        words = [dict(span_id=0, start_ms=65000, end_ms=78000, text='Settings')]
        result = write_plan_files(self.project, self.script, self.base, words)
        text = (self.project/'record-this.md').read_text()
        self.assertIn('1:05', text)
        self.assertIn('about 15 s', text)
        self.assertIn('Keep what is placed, add from new footage', text)
        self.assertEqual(result['record']['seconds'], 13)
        stamps = {p.name: p.stat().st_mtime_ns for p in self.project.glob('motion-graphics-brief.*')}
        stamps['record-this.md'] = (self.project/'record-this.md').stat().st_mtime_ns
        write_plan_files(self.project, self.script, self.base, words)
        self.assertEqual(stamps, {self.project.joinpath(n).name: self.project.joinpath(n).stat().st_mtime_ns for n in stamps})
        brief_stamp = (self.project/'motion-graphics-brief.md').stat().st_mtime_ns
        write_plan_files(self.project, self.script, self.base, [{**words[0], 'start_ms': 66000}])
        self.assertEqual((self.project/'motion-graphics-brief.md').stat().st_mtime_ns, brief_stamp)
        self.assertEqual(write_plan_files(self.project, self.script, self.base, [])['record']['items'], 0)

    def test_new_clip_uses_next_track_and_effects_replay(self):
        layout = default_layout([], [], self.assets)
        hand = default_layout([], [replace(self.clip, run_id=None, owner_section_id=None)], self.assets)['clips'][0]
        hand.update(id='placed:1', origin_kind='placed')
        layout['clips'] = [hand]
        layout['baseline'] = default_layout([], [], self.assets)
        new = replace(self.clip, clip_id='broll:new:section:0:0:0', run_id='new')
        effect = dict(id='highlight', kind='highlight', in_s=10, out_s=11, rect=[.1, .1, .1, .1], enabled=True)
        op = update(clips=[asdict(new)], effects=[dict(clip_id='overlay:'+new.clip_id, effects=[effect], talking_head=False)])
        result, _, overlays = replay_update(layout, [], [], op, self.assets, 30, self.media)
        self.assertIn(hand, result['clips'])
        placed = next(c for c in result['clips'] if c['id'] == 'overlay:'+new.clip_id)
        self.assertEqual(placed['track_id'], 'v3')
        self.assertEqual(placed['effects'], [effect])
        self.assertEqual(overlays[0].effects, [effect])
        self.assertFalse(placed['talking_head'])
        self.assertEqual(hand, layout['clips'][0])

    def test_fill_replay_matches_replace_and_geometry_stays_recorded(self):
        from graycut.broll_run import apply_replace
        new = replace(self.clip, clip_id='broll:new:section:0:0:0', run_id='new', source_in_s=20, source_out_s=24)
        fill = dict(section_ids=['section:0'], clips=[asdict(new)], results=[dict(section_id='section:0')])
        expected = apply_replace([self.clip], dict(kind='broll_replace', run_id='new', **fill), self.assets, 30)
        for layout in (None, default_layout([], [self.clip], self.assets)):
            if layout:
                layout['baseline'] = deepcopy(layout)
            result, _, overlays = replay_update(layout, [], [self.clip], update(fill=fill), self.assets, 30, self.media)
            self.assertEqual([asdict(c) for c in overlays], [asdict(c) for c in expected])
        self.folder('plan', 'plan', 'committed', result=dict(results=[dict(section_id='section:0', draft={'matches': [{}]})]))
        self.assertEqual(unedited_weak(self.project, self.history(), screencast_clips(None, [self.clip], self.media)), set())

    def test_hand_clips_recognize_origins_and_protected_sentences(self):
        layout = default_layout([], [self.clip], self.assets)
        split = deepcopy(layout['clips'][0])
        split.update(id=split['id']+'~edit:right', origin_id=split['origin_id']+'~edit:right')
        placed = {**split, 'id': 'placed:one', 'origin_kind': 'placed'}
        pasted = {**placed, 'id': 'copy:one', 'visible': False}
        layout['clips'] += [split, placed, pasted]
        self.assertEqual({c.clip_id: c.visible for c in hand_clips(layout, [self.clip])}, {'placed:one': True, 'copy:one': False})
        sections = parse_sections(self.script.decode(), normalize_script(self.script.decode())[0])
        plan = deepcopy(self.base)
        plan['passages'][0].update(verdict='motion_graphics')
        plan['passages'][0].pop('record')
        self.assertEqual(candidate_sentences(plan, sections, {0: (0, 120), 1: (120, 180)}), [])
        self.assertEqual(open_ranges([('section:0', 0, 0, 120)], [('hand', 0, 120)], set()), {0: []})

    def test_map_drops_subframe_and_trims_edges_with_audio(self):
        mapping = time_map({0: (0, 120)}, {0: (0, 1)})
        clip = replace(self.clip, duration_frames=1, source_out_s=10+1/30)
        self.assertEqual(map_picks([clip], mapping, [], set(), self.assets), ([], [clip.clip_id]))
        views = screencast_clips(default_layout([], [self.clip], self.assets), [self.clip], self.media)
        edge = replace(self.clip, duration_frames=30, source_out_s=11)
        trims = weak_trims(views, [edge], {views[0]['id']}, 'new', 30)
        self.assertEqual(len(trims), 2)
        self.assertEqual(trims[0]['pieces'], [dict(clip_id=views[0]['id'], start_frame=30, duration_frames=90,
                                                 source_in_s=11, source_out_s=14)])
        self.assertEqual(trims[1]['pieces'][0]['clip_id'], views[0]['audio'][0])

    def test_keep_before_takes_keeps_its_script_basis(self):
        from graycut.screencast_update import run_plan_sha, write_first_cut
        directory = self.folder('keep', 'keep', 'picked')
        capture = json.loads((directory/'capture.json').read_text())
        capture['script_sha256'] = hashlib.sha256(self.script).hexdigest()
        (directory/'capture.json').write_text(json.dumps(capture))
        self.assertEqual(run_plan_sha(self.project, 'keep'), capture['script_sha256'])
        clip = replace(self.clip, run_id='keep')
        write_first_cut(self.project, self.script, None, [clip], self.media)
        snapshot = json.loads((self.project/'broll/first-cut.json').read_text())
        self.assertEqual(snapshot['clips'][0]['plan_sha256'], capture['script_sha256'])

    def test_protected_graphic_passages_still_count_toward_the_cap(self):
        from graycut.broll_media import load_initial_media
        from graycut.screencast_update import script_estimates
        from test_graphics_cap import GraphicsCapTests
        fixture = GraphicsCapTests('run')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.plan({'One': lambda call, context: fixture.submit(call, context, 2), 'Two': fixture.face})
        fixture.replies = {'One': [], 'Two': []}
        aid = next(iter(load_initial_media(fixture.project).values())).asset.id
        end = script_estimates(fixture.script.read_text())[4][1]
        hand = OverlayClip('hand', aid, 0, 1, 0, end, 30/end)
        def empty(call, context):
            reply = call('section_draft', dict(matches=[], unmatched=[], excluded=[], graphics=[]))
            self.assertTrue(json.loads(reply['content'][0]['text'])['valid'])
        def two(call, context):
            fixture.submit(call, context, 2)
            fixture.face(call, context)
        fixture.plan({'One': empty, 'Two': two}, protected=[hand])
        self.assertFalse(fixture.replies['Two'][0]['valid'])


if __name__ == '__main__':
    unittest.main()
