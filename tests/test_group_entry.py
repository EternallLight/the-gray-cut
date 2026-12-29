import json
import unittest
from copy import deepcopy
from dataclasses import asdict
from unittest.mock import patch

from graycut.broll_run import result_path
from graycut.broll_timeline import OverlayClip
from graycut.edits import EditHistory, HistoryError, _validate_history, load_history, replay_edits, replay_media, save_history
from graycut.server import RpcError, talking_head_track_sources
from graycut.tracks import default_layout, public_layout
from test_chat import ChatCase
from test_screencast_update import update


EFFECTS = [dict(id='z1', kind='zoom', in_s=.5, out_s=1.5, rect=[.25, .25, .5, .5], enabled=True, stays_in=False),
           dict(id='h1', kind='highlight', in_s=.6, out_s=1.2, rect=[.3, .3, .2, .1], enabled=True)]
MOTION = dict(offset_x=4, offset_y=0, scale=1.2)


def generate(case):
    case.server.m_edits_apply(dict(kind='overlay_delete', clip_id='overlay'))
    clip = OverlayClip('overlay', 'screen', 0, 2, 30, 60, 1, 'section', 'run', effects=deepcopy(EFFECTS))
    op = dict(kind='broll_replace', run_id='run', section_ids=['section'], clips=[asdict(clip)],
              results=[dict(section_id='section')])
    session = case.server._session
    path = result_path(session.project, 'run')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(op))
    history = session.history.append(op)
    save_history(session.project, history, session.history.revision)
    session.history = history
    case.server._reapply()


def pasted(case):
    snapshot = case.server.m_clipboard_copy(dict(clip_ids=['overlay:overlay'],
                                                expected_revision=case.server._session.history.revision))
    result = case.server.m_edits_apply(dict(kind='timeline_edit', action='paste_clips', snapshot=snapshot, start_frame=120))
    return next(identity for identity in result['created_clip_ids'] if not identity.startswith('audio:'))


def batch(**step):
    return dict(kind='timeline_edit', action='batch', steps=[step])


class GroupCase(ChatCase):
    def layout(self):
        return public_layout(self.server._track_layout(self.server._last))

    def clip(self, identity, layout=None):
        return next(c for c in (layout or self.layout())['clips'] if c['id'] == identity)

    def group(self, *ops):
        return self.server.m_edits_apply(dict(kind='group', ops=list(ops)))

    def test_group_accepts_a_whole_overlay_effect(self):
        self.furnished()
        before = self.layout()
        effect = deepcopy(EFFECTS[1])
        self.group(dict(kind='overlay_effect_set', clip_id='overlay', effect=effect))
        self.assertEqual(self.clip('overlay:overlay')['effects'], [effect])
        self.server = self.opened()
        self.assertEqual(self.clip('overlay:overlay')['effects'], [effect])
        self.result('edits.undo')
        self.assertEqual(self.layout(), before)

    def test_group_undo_redo(self):
        self.furnished()
        before, count = self.layout(), len(self.server._session.history.active)
        self.group(batch(action='clip_motion', clip_id='segment:0', motion=MOTION),
                   dict(kind='overlay_props', clip_id='overlay', visible=False))
        after = self.layout()
        self.assertEqual(self.clip('segment:0')['motion'], MOTION)
        self.assertFalse(self.clip('overlay:overlay')['visible'])
        self.assertEqual(len(self.server._session.history.active), count + 1)
        self.result('edits.undo')
        self.assertEqual(self.layout(), before)
        self.result('edits.redo')
        self.assertEqual(self.layout(), after)

    def test_failed_commit_changes_nothing(self):
        self.furnished()
        before, history = self.layout(), self.server._session.history
        with self.assertRaisesRegex(RpcError, 'Overlay effect no longer exists'):
            self.group(dict(kind='overlay_props', clip_id='overlay', visible=False),
                       dict(kind='overlay_effect', clip_id='overlay', effect_id='missing', enabled=False))
        self.assertEqual(self.server._session.history, history)
        self.assertEqual(self.layout(), before)

    def test_group_does_not_pin_positions_before_a_later_delete(self):
        self.furnished()
        self.group(batch(action='clip_motion', clip_id='segment:0', motion=MOTION),
                   dict(kind='overlay_props', clip_id='overlay', opacity=.8))
        before = self.layout()
        self.server.m_edits_apply(dict(kind='delete', seg_id='1'))
        self.assertEqual(self.clip('segment:2')['start_frame'], 60)
        after = self.layout()
        self.server = self.opened()
        self.assertEqual(self.layout(), after)
        self.result('edits.undo')
        self.assertEqual(self.layout(), before)
        self.result('edits.redo')
        self.assertEqual(self.layout(), after)

    def test_group_does_not_block_a_later_length_change(self):
        self.furnished()
        self.group(batch(action='clip_motion', clip_id='segment:0', motion=MOTION),
                   dict(kind='overlay_props', clip_id='overlay', opacity=.8))
        self.server.m_edits_apply(dict(kind='adjust', seg_id='0', edge='out', delta_ms=500))
        self.assertEqual([self.clip(f'segment:{i}')['start_frame'] for i in range(3)], [0, 75, 135])
        after = self.layout()
        self.server = self.opened()
        self.assertEqual(self.layout(), after)

    def test_failed_replay_opens_with_one_orphan_and_rolls_back(self):
        self.furnished()
        last, history = self.server._last, self.server._session.history
        for ops in ([batch(action='clip_motion', clip_id='segment:0', motion=MOTION),
                     dict(kind='overlay_props', clip_id='missing', visible=False)],
                    [batch(action='clip_motion', clip_id='segment:0', motion=MOTION),
                     batch(action='clip_opacity', clip_id='segment:0', video_fade_in_frames=100)]):
            with self.subTest(ops=ops):
                group = dict(id=history.next_id, kind='group', ops=ops)
                state = replay_edits(last.base, history.active + [group], last.ctx)
                layout = state.layout or default_layout(state.segments, state.overlays, state.assets)
                self.assertEqual(public_layout(layout), self.layout())
                self.assertIsNone(self.clip('segment:0', layout).get('motion'))
                self.assertEqual((state.log[-1]['id'], state.log[-1]['status']), (history.next_id, 'orphaned'))
                self.assertTrue(state.log[-1]['note'])
                self.assertEqual(len(state.log), len(history.active) + 1)

    def test_valid_inners_have_one_applied_log_entry(self):
        self.furnished()
        count = len(self.server._last.edit_log)
        self.group(dict(kind='overlay_props', clip_id='overlay', visible=False),
                   dict(kind='overlay_props', clip_id='overlay', opacity=.8))
        self.assertEqual(len(self.server._last.edit_log), count + 1)
        self.assertEqual(self.server._last.edit_log[-1]['status'], 'applied')
        self.assertEqual(self.clip('overlay:overlay')['opacity'], .8)
        self.assertFalse(self.clip('overlay:overlay')['visible'])

    def test_media_only_replay_keeps_grouped_overlay_settings(self):
        self.furnished()
        self.group(batch(action='clip_motion', clip_id='overlay:overlay', motion=MOTION),
                   dict(kind='overlay_props', clip_id='overlay', visible=False))
        session = self.server._session
        state = replay_media(session.history, session.bin.entries)
        self.assertFalse(state.overlays[0].visible)
        only_layout = session.history.append(dict(kind='group', ops=[batch(action='clip_motion', clip_id='overlay:overlay', motion=MOTION)]))
        self.assertEqual(replay_media(only_layout, session.bin.entries).overlays, state.overlays)

    def test_media_only_replay_rolls_back_the_whole_group_on_a_missing_clip(self):
        self.furnished()
        session = self.server._session
        before = replay_media(session.history, session.bin.entries)
        history = session.history.append(dict(kind='group', ops=[
            dict(kind='overlay_props', clip_id='overlay', visible=False),
            batch(action='clip_motion', clip_id='missing', motion=MOTION)]))
        state = replay_media(history, session.bin.entries)
        self.assertEqual(state.overlays, before.overlays)
        self.assertIsNone(state.layout)
        self.assertEqual((state.log[-1]['kind'], state.log[-1]['status']), ('group', 'orphaned'))

    def test_media_only_replay_checks_prior_track_locks(self):
        self.furnished()
        self.server.m_edits_apply(dict(kind='timeline_edit', action='track_settings', track_id='v2', locked=True))
        session = self.server._session
        history = session.history.append(dict(kind='group', ops=[
            dict(kind='overlay_props', clip_id='overlay', visible=False),
            batch(action='clip_motion', clip_id='overlay:overlay', motion=MOTION)]))
        state = replay_media(history, session.bin.entries)
        self.assertTrue(state.overlays[0].visible)
        self.assertEqual(state.log[-1]['status'], 'orphaned')
        self.assertIn('locked', state.log[-1]['note'])

    def test_media_only_replay_keeps_fill_and_prior_placed_clip_targets(self):
        self.furnished()
        generate(self)
        identity = pasted(self)
        self.group(dict(kind='overlay_effect', clip_id='overlay', effect_id='z1', enabled=False),
                   batch(action='clip_motion', clip_id=identity, motion=MOTION))
        session = self.server._session
        state = replay_media(session.history, session.bin.entries)
        self.assertFalse(state.overlays[0].effects[0]['enabled'])
        self.assertEqual(self.clip(identity, state.layout)['motion'], MOTION)
        self.assertEqual(state.log[-1]['status'], 'applied')

    def test_group_keeps_effects_from_a_screencast_update_in_both_replays(self):
        self.furnished()
        session = self.server._session
        op = update(effects=[dict(clip_id='overlay:overlay', effects=deepcopy(EFFECTS), talking_head=True)])
        path = result_path(session.project, op['run_id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(op))
        history = session.history.append(op)
        save_history(session.project, history, session.history.revision)
        session.history = history
        self.server._reapply()
        self.group(dict(kind='overlay_effect', clip_id='overlay', effect_id='z1', enabled=False))
        self.assertTrue(self.server._checkpoint_eligible(session.history, self.server._last.ctx))
        after = self.layout()
        self.server = self.opened()
        self.assertEqual(self.layout(), after)
        state = replay_media(self.server._session.history, self.server._session.bin.entries)
        self.assertEqual(state.overlays[0].effects, [{**EFFECTS[0], 'enabled': False}, EFFECTS[1]])
        self.assertEqual(state.log[-1]['status'], 'applied')

    def test_history_validation_and_round_trip(self):
        valid = dict(id=1, kind='group', ops=[dict(kind='overlay_props', clip_id='overlay', visible=False)])
        invalid = [{**valid, 'future_rule': True}, {**valid, 'ops': []}, {**valid, 'ops': [{}] * 257},
                   *({**valid, 'ops': [inner]} for inner in (
                       {**valid['ops'][0], 'id': 1}, {**valid['ops'][0], 'graphics': {}}, valid,
                       dict(kind='snapshot'), dict(kind='timeline_edit', action='move'),
                       dict(kind='overlay_props', clip_id='overlay')))]
        for op in invalid:
            with self.subTest(op=op), self.assertRaises(HistoryError):
                _validate_history(dict(ops=[op]))
        history = EditHistory().append({k: v for k, v in valid.items() if k != 'id'})
        folder = self.root / 'round-trip'
        folder.mkdir()
        save_history(folder, history, 0)
        self.assertEqual(load_history(folder), history)

    def test_old_history_has_the_same_actions_and_values(self):
        self.furnished()
        self.server.m_edits_apply(dict(kind='timeline_edit', action='clip_motion', clip_id='segment:0', motion=MOTION))
        self.server.m_edits_apply(dict(kind='overlay_props', clip_id='overlay', visible=False))
        last, history = self.server._last, self.server._session.history
        state = replay_edits(last.base, history.active, last.ctx)
        self.assertEqual(public_layout(state.layout), self.layout())
        self.assertEqual([(e['kind'], e['status']) for e in state.log],
                         [('overlay_place', 'applied'),
                          ('timeline_edit', 'applied'), ('overlay_props', 'applied')])
        self.assertEqual(self.clip('segment:0', state.layout)['motion'], MOTION)
        self.assertFalse(self.clip('overlay:overlay', state.layout)['visible'])

    def test_groups_keep_checkpoints_and_track_guards(self):
        self.furnished()
        self.group(dict(kind='overlay_props', clip_id='overlay', visible=False))
        self.assertTrue(self.server._checkpoint_eligible(self.server._session.history, self.server._last.ctx))
        op = dict(kind='group', ops=[batch(action='place', asset_id='screen', track_id='v1')])
        self.assertEqual(talking_head_track_sources(op), ['screen'])
        with patch.object(self.server._session, 'inputs', []):
            with self.assertRaisesRegex(RpcError, 'V1 and A1'):
                self.server.m_edits_apply(op)
        self.group(batch(action='place', asset_id='screen', track_id='v2', start_frame=120, source_in_s=0, source_out_s=1))
        self.assertEqual(self.server._session.history.active[-1]['ops'][0]['steps'][0]['policy'], 'screencast')

    def test_six_actions_work_in_batches(self):
        self.furnished()
        generate(self)
        identity = pasted(self)
        for step, key, expected in [
            (dict(action='clip_motion', motion=MOTION), 'motion', MOTION),
            (dict(action='clip_opacity', opacity=.8, video_fade_in_frames=15), 'video_fade_in_frames', 15),
            (dict(action='clip_props', visible=False), 'visible', False),
            (dict(action='clip_effect', effect_id='z1', enabled=False), 'effects', [{**EFFECTS[0], 'enabled': False}, EFFECTS[1]]),
            (dict(action='unlink'), 'link_id', None), (dict(action='link'), 'link_id', identity)]:
            with self.subTest(step=step):
                self.server.m_edits_apply(batch(clip_id=identity, **step))
                self.assertEqual(self.server._last.edit_log[-1]['status'], 'applied')
                self.assertEqual(self.clip(identity)[key], expected)


if __name__ == '__main__':
    unittest.main()
