"""Offline development utility. Never fit on evaluation slots or private chats.

Pass separately curated synthetic development panels. Each hyperplane leaves
out one panel. Validate thresholds on unseen sources before considering adoption.
The optional sklearn dependency is deliberately outside the runtime.
"""

from collections.abc import Sequence

from packages.agent_runtime.refund_screen import InviteScreen, Margin


def fit_screen(panels: Sequence[Sequence[tuple[str, bool]]]) -> InviteScreen:
    if not 3 <= len(panels) <= 10:
        raise ValueError("At least three independent panels are needed")
    seen = set()
    for panel in panels:
        for message, label in panel:
            if type(message) is not str or not 0 < len(message) <= 240 or type(label) is not bool:
                raise ValueError("Expected short, labeled synthetic messages")
            key = "".join(message.split()).casefold()
            if not key or key in seen:
                raise ValueError("Empty or repeated training example")
            seen.add(key)
        if {row[1] for row in panel} != {True, False}:
            raise ValueError("Both outcomes are required per panel")
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression

    planes = []
    for omitted in range(len(panels)):
        examples = [row for j, panel in enumerate(panels) if j != omitted for row in panel]
        vectorizer = TfidfVectorizer(
            analyzer="char", ngram_range=(1, 3), min_df=5, sublinear_tf=True
        )
        features = vectorizer.fit_transform([x[0] for x in examples])
        model = LogisticRegression(C=4, solver="liblinear", max_iter=200, random_state=618)
        model.fit(features, [x[1] for x in examples])
        if max(model.n_iter_) >= model.max_iter:
            raise RuntimeError("Training did not converge")
        coordinates = tuple(
            (str(key), float(idf), float(weight))
            for key, idf, weight in zip(
                vectorizer.get_feature_names_out(), vectorizer.idf_, model.coef_[0], strict=True
            )
        )
        planes.append(Margin(float(model.intercept_[0]), coordinates))
    return InviteScreen(tuple(planes))
