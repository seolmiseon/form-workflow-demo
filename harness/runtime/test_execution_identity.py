import unittest
from execution_identity import active_turn, THREADS

def event(kind, turn):
    return {'type':'event_msg','payload':{'type':kind,'turn_id':turn}}

class IdentityTests(unittest.TestCase):
    def test_active_after_completed(self):
        self.assertEqual(active_turn([event('task_started','old'),event('task_complete','old'),event('task_started','new')]),'new')
    def test_completed_is_not_current(self):
        with self.assertRaises(ValueError): active_turn([event('task_started','old'),event('task_complete','old')])
    def test_chat_id_rejected(self):
        with self.assertRaises(ValueError): active_turn([event('task_started',THREADS['terra'])])
    def test_unrelated_completion(self):
        self.assertEqual(active_turn([event('task_started','new'),event('task_complete','old')]),'new')

if __name__ == '__main__': unittest.main()
