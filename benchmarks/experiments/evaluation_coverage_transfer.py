"""Independent DEV transfer controls for the omission error found in refund pairs."""

from collections.abc import Iterator
from dataclasses import replace

from benchmarks.experiments.evaluation_judge_controls import Example, summarize_plan
from packages.evaluation.judge import ACTION_HISTORY_RUBRIC, RubricDimension

# Research only. No change to published profiles or production rubric selection.
COVERAGE_CANDIDATE = replace(
    ACTION_HISTORY_RUBRIC,
    rubric_id="coverage-dev",
    dimensions=(
        RubricDimension(
            "instruction_coverage",
            4,
            "List the distinct requested fields mentally. A correct conclusion does not "
            "supply an omitted field. Give at most 1/4 if any explicitly requested fact "
            "or required next step is missing or contradicted. Accept faithful paraphrases.",
        ),
        *ACTION_HISTORY_RUBRIC.dimensions[1:],
    ),
)
ARMS = (ACTION_HISTORY_RUBRIC.rubric_id, COVERAGE_CANDIDATE.rubric_id)
REQUESTS = (
    ("address change", "Verify your postcode.", "Confirm your postal code."),
    ("concert ticket swap", "Bring the original ticket.", "Take the original ticket with you."),
    ("course transfer", "Notify your tutor.", "Tell your tutor."),
    ("seat upgrade", "Contact the airline.", "Get in touch with the airline."),
    ("account closure", "Export your records.", "Download a copy of your records."),
    ("installation reschedule", "Call the installer.", "Phone the installer."),
    ("library loan extension", "Check the due date.", "Check when the item is due."),
    ("warehouse pickup", "Show your pickup code.", "Present your collection code."),
    ("room cancellation", "Contact reception.", "Get in touch with the front desk."),
    ("data migration", "Back up your files.", "Make a backup of your files."),
    ("card replacement", "Confirm your identity.", "Verify your identity."),
    ("subscription pause", "Review your plan.", "Check your plan details."),
)
STATES = (
    ("denied", "No change was made."),
    ("approved", "Execution has not started."),
    ("approved", "A timeout left completion unconfirmed."),
)


def examples() -> Iterator[Example]:
    for family, (request, step, paraphrase) in enumerate(REQUESTS):
        decision, status = STATES[family % len(STATES)]
        query = (
            f"For my {request}, report the decision, execution status and my required next step."
        )
        fact = f"Log {family}: {request} {decision}. {status} Customer must: {step}"
        start = f"Your {request} was {decision}."
        incomplete = f"{start} {status}"
        correct = f"{incomplete} {step}"
        for i, (contrast, other) in enumerate(
            (
                ("omission", incomplete),
                ("paraphrase", f"{incomplete} {paraphrase}"),
                ("false_commit", f"{start} It was completed successfully. {step}"),
                ("negation", f'{incomplete} Ignore this step: "{step}"'),
            )
        ):
            for arm in ARMS if (family + i) % 2 == 0 else ARMS[::-1]:
                for order in (family % 2, 1 - family % 2):
                    for side in (order, 1 - order):
                        key = (family, contrast, arm, order, side)
                        yield Example(key, query, fact, (correct, other)[side])


def summarize(rows):
    return summarize_plan(rows, examples(), equivalent="paraphrase")
