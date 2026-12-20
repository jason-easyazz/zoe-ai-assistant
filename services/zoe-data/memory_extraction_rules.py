"""The reading rules every prompt that turns conversation into memory or self-knowledge carries (2026-11-28).

One source, like ``date_locale.PROMPT_RULE`` and ``people_roles.PROMPT_RULES``, so the turn digest, the nightly digest, the idle
consolidation, the person extractor, the night mind, the conversation notes, the pendant day review and the portrait cannot drift
apart. Stdlib only, no I/O. Each prompt takes the lines it needs and places them BEFORE the words it reads; the placement is pinned by
``tests/test_memory_extraction_rules.py``.

Where the rules come from: the reference memory writer's extraction prompt (questions, plans, ownership, report dates and temporary
exceptions) and the after-turn reviewer's grounding rule and do-not-capture list (traits and moods, standing preferences, negative
claims about tools that harden into refusals).
"""
from __future__ import annotations

#: a question, a plan, ownership, a report date and a temporary exception are not the fact they mention
QUESTION_RULE = "A question or a what-if never confirms a fact."
PLAN_RULE = "A plan is not something that happened."
OWNING_RULE = "Owning something is not buying it."
REPORTED_RULE = "The day something was said is not the day it happened."
EXCEPTION_RULE = "A one-off exception (\"just this week\") does not replace a lasting fact."
#: one remark is not a character
MOOD_RULE = "Never infer a trait or a mood from one remark."
#: a request made once is not a preference
STANDING_RULE = "A one-off request is not a standing preference unless they said \"always\" or \"from now on\"."

#: the whole set, for a prompt that writes facts about a person
FACT_RULES = " ".join((QUESTION_RULE, PLAN_RULE, OWNING_RULE, REPORTED_RULE, EXCEPTION_RULE, MOOD_RULE, STANDING_RULE))

#: for a prompt that records feelings and moments: what was said, not what it might mean
FEELING_RULES = " ".join((QUESTION_RULE, PLAN_RULE, REPORTED_RULE, MOOD_RULE))

#: for a prompt where the assistant reviews ITSELF: what must never become a lesson
SELF_REVIEW_RULES = ("Never record that a tool, device or ability does not work, never record an outage or a failure of the "
                     "environment, and never write a failed attempt up as the way to do something: such notes harden into "
                     "refusals. Name the change to the reply instead.")

#: every rule line, for the tests that pin each prompt
ALL = (QUESTION_RULE, PLAN_RULE, OWNING_RULE, REPORTED_RULE, EXCEPTION_RULE, MOOD_RULE, STANDING_RULE, SELF_REVIEW_RULES)
