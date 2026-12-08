from collections import defaultdict
from itertools import combinations
from typing import NamedTuple


class Match(NamedTuple):
    name: str
    score: int
    questions: tuple[int, ...]

    def spreadsheet_row(self):
        return [self.name, self.score, ", ".join(map(str, self.questions))]


class Pair(NamedTuple):
    user_id_a: int
    user_id_b: int
    score: int
    questions: tuple[int, ...]


def _encode(users, questions, answers):
    indices = {
        q.text if hasattr(q, "text") else q["text"]: i for i, q in enumerate(questions)
    }
    known_count = len(indices)
    ids = {user["user_id"] for user in users if user["status"] == "complete"}
    option_ids = {}
    encoded = {uid: {} for uid in ids}
    for answer in answers:
        uid = answer["user_id"]
        if uid not in ids:
            continue
        # Older databases can contain answers with no current question.
        index = indices.setdefault(answer["question_text"], len(indices))
        option = answer["answer_text"]
        encoded[uid][index] = option_ids.setdefault(option, len(option_ids))
    return encoded, known_count


def _compare(uid, other, encoded, known_count):
    left, right = encoded[uid], encoded[other]
    if len(left) > len(right):
        left, right = right, left
    matched = [
        index for index, option in left.items() if right.get(index, -1) == option
    ]
    questions = tuple(sorted(index + 1 for index in matched if index < known_count))
    return Pair(min(uid, other), max(uid, other), len(matched), questions)


def recalculate_all_matches(users, questions, answers):
    encoded, known_count = _encode(users, questions, answers)
    return [
        _compare(a, b, encoded, known_count)
        for a, b in combinations(sorted(encoded), 2)
    ]


def recalculate_user_matches(user_id, users, questions, answers):
    return recalculate_changed_matches({user_id}, users, questions, answers)


def recalculate_changed_matches(user_ids, users, questions, answers):
    encoded, known_count = _encode(users, questions, answers)
    dirty = user_ids & encoded.keys()
    return [
        _compare(uid, other, encoded, known_count)
        for uid in sorted(dirty)
        for other in encoded
        if uid != other and (other not in dirty or uid < other)
    ]


def _compatible(left, right):
    left_gender, left_preference = left
    right_gender, right_preference = right
    return left_preference in ("all", right_gender) and right_preference in (
        "all",
        left_gender,
    )


def format_matches(users, pairs):
    completed = {u["user_id"]: u for u in users if u["status"] == "complete"}
    order = {uid: i for i, uid in enumerate(completed)}
    names = {uid: f"{u['name']} (@{u['username']})" for uid, u in completed.items()}
    preferences = {
        uid: ((u["gender"] or "").lower(), (u["looking_for"] or "").lower())
        for uid, u in completed.items()
    }
    neighbors = defaultdict(list)
    for a, b, score, questions in pairs:
        mutual = _compatible(preferences[a], preferences[b])
        neighbors[a].append((b, score, questions, mutual))
        neighbors[b].append((a, score, questions, mutual))

    summary = []
    personal = {}
    for uid in completed:
        candidates = sorted(neighbors[uid], key=lambda row: (-row[1], order[row[0]]))
        personal[uid] = [
            Match(names[other], score, questions)
            for other, score, questions, _ in candidates
        ]
        best = next(
            (match for match, row in zip(personal[uid], candidates) if row[3]),
            Match("Нет мэтчей", 0, ()),
        )
        summary.append([names[uid], *best.spreadsheet_row()])
    return summary, personal


def calculate_matches(users, questions, answers):
    """Return summary rows and sorted matches for every completed user."""
    return format_matches(users, recalculate_all_matches(users, questions, answers))
