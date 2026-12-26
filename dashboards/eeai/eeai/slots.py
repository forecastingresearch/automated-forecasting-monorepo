"""Which instrument's forecast fills each place on the page.

A question has three places: its card, the direct forecast in its dialog, and
the human forecast beside it. Each place is filled by one forecast of one
instrument. When a composed card forecast does not exist yet, the card shows
the direct forecast without the detailed tag, and switches once a simulated
composed run exists.

Questions not named in CARDS have the direct instrument's forecast on their card.
"""
from typing import NamedTuple


class Slot(NamedTuple):
    instrument: str         # "direct", "composed" or "human"
    question: str           # the question's id in that instrument


class Slots(NamedTuple):
    card: Slot
    direct: Slot
    human: Slot
    human_on_chart: bool    # drawn on the card's chart: only when the humans were asked the question as worded


CARDS = {"gdp_growth": Slot("composed", "gdp_growth")}


def slots(question):
    """One of the page's questions (a question of the direct instrument) -> its Slots."""
    qid = question["id"]
    return Slots(card=CARDS.get(qid, Slot("direct", qid)), direct=Slot("direct", qid),
                 human=Slot("human", question.get("survey_question", qid)),
                 human_on_chart=question.get("as_surveyed", True))
