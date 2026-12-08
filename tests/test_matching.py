import unittest
from unittest.mock import patch

import matching


def user(uid, gender, preference, status="complete"):
    return {
        "user_id": uid,
        "name": f"User {uid}",
        "username": None,
        "gender": gender,
        "looking_for": preference,
        "status": status,
    }


def answer(uid, text, option):
    return {"user_id": uid, "question_text": text, "answer_text": option}


class MatchingTest(unittest.TestCase):
    def test_summary_preferences_and_personal_order_zero_matches(self):
        users = [
            user(1, "male", "female"),
            user(2, "male", "male"),
            user(3, "female", "all"),
            user(4, "female", "female"),
            user(5, "male", "all", "answering"),
        ]
        questions = [{"text": "Q2"}, {"text": "Q1"}]
        answers = [answer(i, "Q1", "same") for i in [1, 2, 3, 5]]
        summary, personal = matching.calculate_matches(users, questions, answers)
        self.assertEqual(summary[0], ["User 1 (@None)", "User 3 (@None)", 1, "2"])
        self.assertEqual(summary[1], ["User 2 (@None)", "Нет мэтчей", 0, ""])
        self.assertEqual(
            [row.name for row in personal[1]],
            ["User 2 (@None)", "User 3 (@None)", "User 4 (@None)"],
        )
        self.assertEqual(personal[1][0].questions, (2,))
        self.assertEqual(personal[1][-1].score, 0)
        self.assertNotIn(5, personal)

    def test_incremental_recomputes_each_related_pair_once(self):
        users = [user(i, "male", "all") for i in range(1, 8)]
        answers = [answer(i, "Q", str(i % 2)) for i in range(1, 8)]
        questions = [{"text": "Q"}]
        all_pairs = matching.recalculate_all_matches(users, questions, answers)
        with patch("matching._compare", wraps=matching._compare) as compare:
            pairs = matching.recalculate_changed_matches(
                {2, 3}, users, questions, answers
            )
        expected = [
            pair for pair in all_pairs if {pair.user_id_a, pair.user_id_b} & {2, 3}
        ]
        self.assertCountEqual(pairs, expected)
        self.assertEqual(compare.call_count, 11)
        self.assertEqual(
            len(matching.recalculate_user_matches(7, users, questions, answers)), 6
        )

    def test_legacy_orphan_answer_preserves_score_without_question_number(self):
        users = [user(1, "male", "all"), user(2, "female", "all")]
        (pair,) = matching.recalculate_all_matches(
            users, [{"text": "Q"}], [answer(1, "Old", "A"), answer(2, "Old", "A")]
        )
        self.assertEqual((pair.score, pair.questions), (1, ()))
