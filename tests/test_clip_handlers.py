"""Exercise note edits against a clip with real range filtering."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from remote_script.LiveMCP.handlers import clips


class Clip:
    name = "Test"
    length = 4

    def __init__(self):
        self.notes = [NS(pitch=48, start_time=1, duration=0.5, velocity=82, mute=True,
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
        self.notes.extend(specs)
        if self.fail_next_add:
            self.fail_next_add = False
            raise RuntimeError("Insert failed")


class ClipTests(unittest.TestCase):
    def setUp(self):
        self.clip = Clip()
        slot = NS(has_clip=True, clip=self.clip)
        self.surface = NS(song=lambda: NS(tracks=[NS(clip_slots=[slot])]))
        self.params = {"track_index": 0, "clip_index": 0}
        modules = mock.patch.dict(sys.modules, {"Live.Clip": NS(MidiNoteSpecification=NS)})
        modules.start()
        self.addCleanup(modules.stop)

    def test_whole_clip_edits_include_notes_outside_offset_loop(self):
        clip = self.clip
        clip.loop_start = 8
        clip.loop_end = 12
        clip.notes += [NS(**dict(vars(clip.notes[0]), start_time=t)) for t in (-1, 6, 10)]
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
        original = vars(self.clip.notes[0]).copy()
        self.clip.fail_next_add = True
        params = dict(self.params, notes=[{"pitch": 60, "start_time": 0, "duration": 1}])
        with self.assertRaisesRegex(RuntimeError, "Insert failed"):
            clips.replace_all_notes(self.surface, params)
        self.assertEqual([vars(n) for n in self.clip.notes], [original])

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
