"""Exercise note edits against a clip with real range filtering."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from livemcp.tools import clips as clip_tools
from remote_script.LiveMCP.handlers import clips


class Clip:
    name = "Test"
    length = 4

    def __init__(self):
        self.notes = [NS(note_id=1, pitch=48, start_time=1, duration=0.5, velocity=82, mute=True,
                         probability=0.75, velocity_deviation=4, release_velocity=37)]
        self.removals = 0
        self.fail_next_add = False

    def get_notes_extended(self, from_pitch, pitch_span, from_time, time_span):
        return [n for n in self.notes if from_pitch <= n.pitch < from_pitch + pitch_span
                and from_time <= n.start_time < from_time + time_span]

    def remove_notes_extended(self, *args, **kwargs):
        self.removals += 1
        for note in self.get_notes_extended(*args, **kwargs):
            self.notes.remove(note)

    def add_new_notes(self, specs):
        for spec in specs:
            note_id = max((n.note_id for n in self.notes), default=0) + 1
            self.notes.append(NS(note_id=note_id, **vars(spec)))
        if self.fail_next_add:
            self.fail_next_add = False
            raise RuntimeError("Insert failed")


class IdClip(Clip):
    def remove_notes_by_id(self, ids):
        self.removals += 1
        self.notes[:] = [n for n in self.notes if n.note_id not in ids]


class ClipTests(unittest.TestCase):
    def setUp(self):
        self.clip = Clip()
        slot = NS(has_clip=True, clip=self.clip)
        self.slots = [slot]
        self.surface = NS(song=lambda: NS(tracks=[NS(clip_slots=self.slots)]))
        self.params = {"track_index": 0, "clip_index": 0}
        modules = mock.patch.dict(sys.modules, {"Live.Clip": NS(MidiNoteSpecification=NS)})
        modules.start()
        self.addCleanup(modules.stop)

    def test_duplicate_requires_explicit_overwrite_for_occupied_slot(self):
        source = self.slots[0]
        original = Clip()
        original.notes[0].pitch = 72
        target = NS(has_clip=True, clip=original)
        self.slots.append(target)
        source.duplicate_clip_to = mock.Mock(side_effect=lambda dst: setattr(dst, "clip", Clip()))
        params = dict(self.params, target_track_index=0, target_clip_index=1)
        for options in ({}, {"overwrite": False}, {"overwrite": "false"}, {"overwrite": 1}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "overwrite"):
                clips.duplicate_clip(self.surface, dict(params, **options))
            self.assertIs(target.clip, original)
            self.assertEqual(target.clip.notes[0].pitch, 72)
        source.duplicate_clip_to.assert_not_called()
        clips.duplicate_clip(self.surface, dict(params, overwrite=True))
        source.duplicate_clip_to.assert_called_once_with(target)
        self.assertIsNot(target.clip, original)
        target.has_clip = False
        target.clip = None
        self.assertTrue(clips.duplicate_clip(self.surface, params)["duplicated"])
        self.assertIsNotNone(target.clip)

    @mock.patch.object(clip_tools, "get_connection")
    def test_duplicate_tool_forwards_consent(self, connection):
        send = connection.return_value.send_command
        send.return_value = {}
        clip_tools.duplicate_clip(0, 0, 0, 1)
        self.assertIs(send.call_args.args[1]["overwrite"], False)
        clip_tools.duplicate_clip(0, 0, 0, 1, overwrite=True)
        self.assertIs(send.call_args.args[1]["overwrite"], True)

    @mock.patch.object(clip_tools, "get_connection")
    def test_positional_curve_keeps_default_step_length(self, connection):
        send = connection.return_value.send_command
        send.return_value = {}
        clip_tools.insert_clip_envelope_step(0, 0, 0, 0, 2, 0.75, -0.5)
        params = send.call_args.args[1]
        self.assertEqual((params["curve"], params["length"]), (-0.5, 0.25))
        clip_tools.insert_clip_envelope_step(0, 0, 0, 0, 2, 0.75, -0.5, length=1)
        params = send.call_args.args[1]
        self.assertEqual((params["curve"], params["length"]), (-0.5, 1))

    def test_whole_clip_edits_include_notes_outside_offset_loop(self):
        clip = self.clip
        clip.loop_start = 8
        clip.loop_end = 12
        clip.notes += [NS(**dict(vars(clip.notes[0]), start_time=t, note_id=i))
                       for i, t in enumerate((-1, 6, 10), 2)]
        for read in (clips.get_notes_from_clip, clips.get_notes_extended):
            data = read(self.surface, self.params)
            self.assertEqual([n["start_time"] for n in data["notes"]], [1, -1, 6, 10])
        clips.replace_all_notes(self.surface, dict(self.params, notes=data["notes"]))
        self.assertEqual(len(clip.notes), 4)
        clip.apply_note_modifications = mock.Mock()
        edits = [{"pitch": 48, "start_time": 6, "velocity": 55}]
        result = clips.modify_notes(self.surface, dict(self.params, modifications=edits))
        self.assertEqual(result["notes_modified"], 1)
        self.assertEqual(clip.notes[2].velocity, 55)
        clips.clear_clip_notes(self.surface, self.params)
        self.assertEqual(clip.notes, [])

    def test_full_clip_api_clears_exact_ids(self):
        self.clip.notes[0].note_id = 4
        self.clip.notes[0].start_time = 12
        self.clip.get_all_notes_extended = lambda: self.clip.notes
        self.clip.remove_notes_by_id = mock.Mock()
        clips.clear_clip_notes(self.surface, self.params)
        self.clip.remove_notes_by_id.assert_called_once_with((4,))

    def test_bad_final_note_does_not_clear_clip(self):
        good = {"pitch": 60, "start_time": 0, "duration": 1}
        for bad in ({"pitch": 60, "start_time": 0}, dict(good, pitch=128),
                    dict(good, duration=float("nan")), dict(good, probability=2)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                clips.replace_all_notes(self.surface, dict(self.params, notes=[good, bad]))
            self.assertEqual(self.clip.removals, 0)

    def test_failed_insert_restores_original_extended_values(self):
        self.slots[0].clip = self.clip = IdClip()
        note = self.clip.notes[0]
        note.expression = {"pitch": (0, 2), "pressure": (12, 45), "slide": (34, 56)}
        original = vars(self.clip.notes[0]).copy()
        self.clip.fail_next_add = True
        params = dict(self.params, notes=[{"pitch": 60, "start_time": 0, "duration": 1}])
        # A failed addition must leave a retained note's expression intact.
        params["notes"].extend(clips.get_notes_extended(self.surface, self.params)["notes"])
        with self.assertRaisesRegex(RuntimeError, "Insert failed"):
            clips.replace_all_notes(self.surface, params)
        self.assertEqual([vars(n) for n in self.clip.notes], [original])
        self.assertIs(self.clip.notes[0], note)
        self.assertEqual(note.expression["pressure"], (12, 45))

    def test_different_melody_replaces_all_notes_and_empty_list_clears(self):
        for double in (Clip, IdClip):
            with self.subTest(double=double):
                clip = self.slots[0].clip = double()
                clip.notes.append(NS(**dict(vars(clip.notes[0]), note_id=2, start_time=6)))
                notes = [{"pitch": 60, "start_time": 0, "duration": 1},
                         {"pitch": 62, "start_time": 1, "duration": 2}]
                result = clips.replace_all_notes(self.surface, dict(self.params, notes=notes))
                self.assertEqual(result["notes_replaced"], 2)
                self.assertEqual([(n.pitch, n.start_time, n.duration) for n in clip.notes],
                                 [(60, 0, 1), (62, 1, 2)])
                clips.replace_all_notes(self.surface, dict(self.params, notes=[]))
                self.assertEqual(clip.notes, [])

    def test_failed_insertion_restores_removed_notes_and_warns_about_expression(self):
        for double in (Clip, IdClip):
            with self.subTest(double=double):
                clip = self.slots[0].clip = double()
                clip.notes[0].expression = {"slide": (10, 50)}
                before = clips.get_notes_extended(self.surface, self.params)
                clip.fail_next_add = True
                notes = [{"pitch": 60, "start_time": 0, "duration": 1}]
                with self.assertRaisesRegex(RuntimeError, "Insert failed.*expression"):
                    clips.replace_all_notes(self.surface, dict(self.params, notes=notes))
                self.assertFalse(clip.fail_next_add)
                self.assertEqual(clips.get_notes_extended(self.surface, self.params), before)
                self.assertFalse(hasattr(clip.notes[0], "expression"))

    def test_mixed_failure_removes_then_edits_then_adds_and_recovers(self):
        clip = self.slots[0].clip = IdClip()
        kept = clip.notes[0]
        clip.notes.append(NS(**dict(vars(kept), note_id=2, start_time=2)))
        kept.expression = {"pressure": (0, 127)}
        before = clips.get_notes_extended(self.surface, self.params)
        events = []
        remove = clip.remove_notes_by_id
        insert = clip.add_new_notes

        def apply(notes):
            self.assertEqual([n.note_id for n in notes], [kept.note_id])
            events.append(("edit", notes[0].velocity))

        def delete(ids):
            events.append(("remove", tuple(ids)))
            remove(ids)

        def add(specs):
            events.append(("insert", specs[0].pitch))
            insert(specs)

        clip.remove_notes_by_id = delete
        clip.apply_note_modifications = apply
        clip.add_new_notes = add
        clip.fail_next_add = True
        notes = [{"pitch": 48, "start_time": 1, "duration": 0.5, "velocity": 99},
                 {"pitch": 64, "start_time": 3, "duration": 1}]
        with self.assertRaisesRegex(RuntimeError, "Insert failed.*expression"):
            clips.replace_all_notes(self.surface, dict(self.params, notes=notes))
        self.assertEqual(events[:3], [("remove", (2,)), ("edit", 99), ("insert", 64)])
        self.assertEqual(clips.get_notes_extended(self.surface, self.params), before)
        self.assertIs(clip.notes[0], kept)
        self.assertEqual(kept.expression, {"pressure": (0, 127)})

    def test_edit_failure_restores_removed_note_without_adding_new_notes(self):
        clip = self.clip
        kept = clip.notes[0]
        kept.expression = {"slide": (2, 5)}
        # The removed note overlaps the retained onset on a range-only host.
        clip.notes.append(NS(**dict(vars(kept), note_id=2, start_time=0.75)))
        before = clips.get_notes_extended(self.surface, self.params)
        clip.apply_note_modifications = mock.Mock(side_effect=[RuntimeError("Edit failed"), None])
        notes = [{"pitch": 48, "start_time": 1, "duration": 1},
                 {"pitch": 62, "start_time": 3, "duration": 1}]
        with self.assertRaisesRegex(RuntimeError, "Edit failed.*expression"):
            clips.replace_all_notes(self.surface, dict(self.params, notes=notes))
        self.assertEqual(clips.get_notes_extended(self.surface, self.params), before)
        self.assertIs(clip.notes[0], kept)
        self.assertEqual(kept.expression, {"slide": (2, 5)})

    def test_partial_removal_only_restores_missing_notes(self):
        clip = self.slots[0].clip = IdClip()
        untouched = clip.notes[0]
        clip.notes.append(NS(**dict(vars(untouched), note_id=2, start_time=2)))
        before = clips.get_notes_extended(self.surface, self.params)

        def partial_remove(ids):
            clip.notes.pop()
            raise RuntimeError("Removal failed")

        clip.remove_notes_by_id = partial_remove
        with self.assertRaisesRegex(RuntimeError, "Removal failed.*expression"):
            clips.replace_all_notes(self.surface, dict(self.params, notes=[]))
        self.assertEqual(clips.get_notes_extended(self.surface, self.params), before)
        self.assertIs(clip.notes[0], untouched)

    def test_touching_notes_are_allowed_and_last_duplicate_wins(self):
        original = self.clip.notes[0]
        original.expression = {"pressure": (0, 127)}
        self.clip.apply_note_modifications = mock.Mock()
        notes = [{"pitch": 48, "start_time": 1, "duration": 0.75},
                 {"pitch": 48, "start_time": 1.25, "duration": 1},
                 {"pitch": 48, "start_time": 1, "duration": 0.25},
                 {"pitch": 48, "start_time": 1.25, "duration": 2}]
        result = clips.replace_all_notes(self.surface, dict(self.params, notes=notes))
        self.assertEqual(result["notes_replaced"], 2)
        self.assertEqual([(n.start_time, n.duration) for n in self.clip.notes],
                         [(1, 0.25), (1.25, 2)])
        self.assertIs(self.clip.notes[0], original)
        self.assertEqual(original.expression, {"pressure": (0, 127)})

    def test_overlap_is_rejected_before_any_write(self):
        original = self.clip.notes[0]
        original.expression = {"pressure": (0, 127)}
        self.clip.notes.append(NS(**dict(vars(original), note_id=2, start_time=3)))
        self.clip.apply_note_modifications = mock.Mock()
        self.clip.add_new_notes = mock.Mock()
        before = clips.get_notes_extended(self.surface, self.params)
        retained = {"pitch": 48, "start_time": 1, "duration": 0.5, "velocity": 99}
        for notes in (
            [retained, dict(retained, start_time=0, duration=2)],
            [retained, dict(retained, start_time=1.25)],
            [dict(retained, start_time=4), dict(retained, start_time=4.25)],
            [dict(retained, duration=3), dict(retained, start_time=3)],
        ):
            with self.subTest(notes=notes), self.assertRaisesRegex(ValueError, "overlap"):
                clips.replace_all_notes(self.surface, dict(self.params, notes=notes))
            self.assertEqual(clips.get_notes_extended(self.surface, self.params), before)
            self.assertIs(self.clip.notes[0], original)
            self.assertEqual(original.expression, {"pressure": (0, 127)})
            self.assertEqual(self.clip.removals, 0)
            self.clip.apply_note_modifications.assert_not_called()
            self.clip.add_new_notes.assert_not_called()

    def test_retained_overlap_can_remain_but_cannot_hide_a_new_overlap(self):
        original = self.clip.notes[0]
        original.duration = 3
        self.clip.notes.append(NS(**dict(vars(original), note_id=2, start_time=2, duration=0.5)))
        notes = clips.get_notes_extended(self.surface, self.params)["notes"]
        notes.append({"pitch": 49, "start_time": 2, "duration": 1})
        clips.replace_all_notes(self.surface, dict(self.params, notes=notes))
        self.assertIs(self.clip.notes[0], original)
        self.assertEqual(self.clip.removals, 0)
        self.assertEqual(len(self.clip.notes), 3)
        notes.append({"pitch": 48, "start_time": 3, "duration": 1})
        with self.assertRaisesRegex(ValueError, "overlap"):
            clips.replace_all_notes(self.surface, dict(self.params, notes=notes))
        self.assertEqual(len(self.clip.notes), 3)

    def test_tool_explains_when_expression_is_lost(self):
        description = " ".join(clip_tools.replace_all_notes.__doc__.split())
        self.assertIn("same pitch and start time keep their expression", description)
        self.assertIn("Removed notes lose", description)

    def test_extended_round_trip_keeps_note_identity_and_expression(self):
        original = self.clip.notes[0]
        original.expression = {"pitch": (0, 1, 0)}
        self.clip.apply_note_modifications = mock.Mock()
        data = clips.get_notes_extended(self.surface, self.params)
        clips.replace_all_notes(self.surface, data)
        self.assertIs(self.clip.notes[0], original)
        data["notes"][0]["velocity"] = 93
        clips.replace_all_notes(self.surface, data)
        self.clip.apply_note_modifications.assert_called_once_with([original])
        self.assertEqual(original.velocity, 93)
        self.assertEqual(original.expression, {"pitch": (0, 1, 0)})
        self.assertEqual(self.clip.removals, 0)

    def test_insert_and_edit_keep_the_original_id(self):
        self.clip.apply_note_modifications = mock.Mock()
        original = self.clip.notes[0]
        notes = [{"pitch": 60, "start_time": 0, "duration": 1},
                 {"pitch": 48, "start_time": 1, "duration": 0.5, "velocity": 90}]
        result = clips.replace_all_notes(self.surface, dict(self.params, notes=notes))
        self.assertEqual(result["notes_replaced"], 2)
        self.assertIs(self.clip.notes[0], original)
        self.assertEqual((original.note_id, original.velocity), (1, 90))
        self.assertEqual(self.clip.notes[1].pitch, 60)
        self.clip.apply_note_modifications.assert_called_once_with([original])
        self.assertEqual(self.clip.removals, 0)

    def test_batch_edits_scan_once_and_preserve_first_match_across_buckets(self):
        class CountedNotes(list):
            scans = 0

            def __iter__(self):
                self.scans += 1
                return super().__iter__()

        notes = CountedNotes([NS(pitch=48, start_time=t, velocity=1)
                              for t in (1.0011, 1.0008, 2, 3)])
        self.clip.get_all_notes_extended = lambda: notes
        self.clip.apply_note_modifications = mock.Mock()
        edits = [{"pitch": 48, "start_time": t, "velocity": 70} for t in (1.0009, 2, 3, 4)]
        result = clips.modify_notes(self.surface, dict(self.params, modifications=edits))
        self.assertEqual(notes.scans, 1)
        self.assertEqual(result["notes_modified"], 3)
        self.assertEqual([n.velocity for n in notes], [70, 1, 70, 70])
        self.clip.apply_note_modifications.assert_called_once_with(notes)
